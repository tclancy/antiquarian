"""Phase-3 progressive multi-document synthesis (`index.md`, `modules/*.md`, `mysteries.md`).

Produces a concise, linked Markdown tree under ``<repo>/.antiquarian/``:
- ``index.md`` — 1-screen Repo Summary ("The History of What") + drill-down map (<= 450 words)
- ``modules/<slug>.md`` — HEAD-backward Module Field Guides ("The History of Why"),
  word-budgeted proportionally to module size & commit history
- ``mysteries.md`` — First-class Unsolved Mystery Questions (``[M1]..[Mn]``)
- Optional ``.antiquarian/answers.md`` ingestion so maintainer oral history resolves
  open mysteries into documented Chesterton's Fences on subsequent runs.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import warnings

from antiquarian.admissions import extract_file_admissions
from antiquarian.backends import DEFAULT_BACKEND, NarrativeBackend
from antiquarian.cache import (
    cache_path_for_repo,
    get_dossier,
    get_pr_issue_record,
    known_mined_shas,
    list_mined_commits,
    open_cache,
    put_dossier,
    put_mined_commit,
    put_pr_issue_record,
)
from antiquarian.identity import coalesce_by_email
from antiquarian.mining import mine_repo_history
from antiquarian.models import CodeAdmission, MinedCommit, PrIssueRecord
from antiquarian.profile import build_acts, build_author_baselines, build_co_changes
from antiquarian.prs import detect_github_repo, fetch_prs_and_issues_batch
from antiquarian.selection import select_files
from antiquarian.triage import (
    RepoClassification,
    SelectedDiff,
    WordBudget,
    _read_head_text,
    classify_repo_files,
    compute_word_budget,
    redact_sensitive_literals,
    select_inflection_diffs,
)

PROMPT_VERSION = 1
MYSTERIES_DELIMITER = "<!-- ANTIQUARIAN_MYSTERIES -->"
_ANSWER_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_MYSTERY_HEADING_RE = re.compile(r"^###\s+(?:\[M\d*\]\s*)?(.+?)\s*$", re.MULTILINE)


def _noop(_msg: str) -> None:
    pass


@dataclass(frozen=True)
class OralAnswer:
    """One maintainer-supplied answer from ``.antiquarian/answers.md``."""

    heading: str
    body: str


@dataclass(frozen=True)
class MysteryEntry:
    """One concrete ``HEAD``/diff mystery extracted from a module dossier."""

    module_name: str
    question: str
    body: str


@dataclass(frozen=True)
class SurveyV2Result:
    """Written paths and synthesized index markdown from a v2 survey run."""

    index_markdown: str
    index_path: Path
    module_paths: dict[str, Path]
    mysteries_path: Path
    llm_calls_made: int


def module_slug(module_name: str) -> str:
    """Filesystem-safe slug for ``modules/<slug>.md``."""
    return module_name.strip("/").replace("/", "__") or "root"


def count_words(markdown: str) -> int:
    """Whitespace word count for proportional verbosity checks."""
    return len(markdown.split())


def load_oral_history_answers(repo_path: str | Path) -> tuple[OralAnswer, ...]:
    """Read optional ``<repo>/.antiquarian/answers.md`` into ``OralAnswer`` records."""
    ans_path = Path(repo_path) / ".antiquarian" / "answers.md"
    if not ans_path.is_file():
        return ()
    text = ans_path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return ()

    matches = list(_ANSWER_HEADING_RE.finditer(text))
    if not matches:
        return (OralAnswer(heading="General Notes", body=text),)

    answers: list[OralAnswer] = []
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if body:
            answers.append(OralAnswer(heading=match.group(1).strip(), body=body))
    return tuple(answers)


def split_module_and_mysteries(
    module_name: str, raw_markdown: str
) -> tuple[str, list[MysteryEntry]]:
    """Split module prose from ``<!-- ANTIQUARIAN_MYSTERIES -->`` blocks."""
    guide_part, sep, myst_part = raw_markdown.partition(MYSTERIES_DELIMITER)
    clean_guide = guide_part.strip()
    if not sep or not myst_part.strip():
        return clean_guide, []

    matches = list(_MYSTERY_HEADING_RE.finditer(myst_part))
    entries: list[MysteryEntry] = []
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(myst_part)
        body = myst_part[start:end].strip()
        question = match.group(1).strip()
        if question and question.lower() != "none":
            entries.append(
                MysteryEntry(module_name=module_name, question=question, body=body)
            )
    return clean_guide, entries


def assemble_mysteries_markdown(
    project_name: str, entries: Sequence[MysteryEntry]
) -> str:
    """Build ``.antiquarian/mysteries.md`` with sequential ``[M1]..[Mn]`` anchors."""
    lines = [
        "[← Repo Summary](index.md)",
        "",
        f"# Unsolved Mysteries — `{project_name}`",
        "",
    ]
    if not entries:
        lines.append(
            "No open historical mysteries currently flagged. "
            "(All observed anomalies are accounted for in the module field guides.)"
        )
    else:
        lines.append(
            "Concrete `HEAD` or diff anomalies whose *What* is visible in git, paired "
            "with the competing *Why* hypotheses the surviving record cannot disambiguate. "
            "To answer one, add `## M<n>` to `.antiquarian/answers.md` and re-run `antiquarian survey`."
        )
        lines.append("")
        for idx, entry in enumerate(entries, start=1):
            slug = module_slug(entry.module_name)
            lines.append(f"### [M{idx}] {entry.question}")
            lines.append(f"*Module:* [`{entry.module_name}`](modules/{slug}.md)")
            if entry.body:
                lines.append("")
                lines.append(entry.body)
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _format_module_document(
    module_name: str,
    guide_body: str,
    numbered_mysteries: list[tuple[int, MysteryEntry]],
    module_files: Sequence[str] = (),
) -> str:
    """Wrap a module's synthesized body with navigation links to index & mysteries."""
    lines = [
        "[← Repo Summary](../index.md) · [Unsolved Mysteries](../mysteries.md)",
        "",
        f"# Module `{module_name}` — Why Field Guide",
    ]
    if module_files:
        files_str = ", ".join(f"`{fp}`" for fp in module_files)
        lines.extend(["", f"*Files:* {files_str}"])
    lines.extend(["", guide_body.strip()])
    if numbered_mysteries:
        lines.extend(["", "## Open Mysteries in This Module", ""])
        for num, item in numbered_mysteries:
            lines.append(f"- **[M{num}]** [{item.question}](../mysteries.md)")
    return "\n".join(lines).rstrip() + "\n"


def _build_module_system_prompt(budget: WordBudget) -> str:
    return f"""\
You are Antiquarian, a software historian writing a concise **HEAD-Backward Module "Why" Field Guide**.

# Strict Length & Filtering Rules (Mandatory)
- **HARD WORD CAP:** Keep the Module Guide (everything ABOVE `{MYSTERIES_DELIMITER}`) strictly between **{budget.min_words} and {budget.max_words} words** (never exceed {budget.max_words} words).
- **ARCHAEOLOGY, NOT STATIC LINTING:** Do NOT act like a linter or bug auditor. Omit unused imports, typos, minor exception mismatches, or PEP 8 nits. Only include a broken seam `[R*]` if git diffs prove a **historical regression** (an earlier commit worked and a later commit broke it) or a **mid-flight OS/architecture migration**. Unexplained dead imports or abrupt edits belong ONLY as 2-sentence questions below `{MYSTERIES_DELIMITER}`.
- **BLAMELESS POSTMORTEM VOICE:** Direct, concrete, zero personal blame ("blame/fault/culprit" banned), zero verbal-tic hedging ("appears to have" / "the evidence suggests" banned when code + diffs prove the fact). Cite exact `file:line` and 8-char commit SHAs.
- **ORAL HISTORY:** If `<ORAL_HISTORY_ANSWERS>` resolves an anomaly, fold that explanation into Chesterton's Fences or Broken Seams & Graveyard (tagged `[Oral History]`) and DO NOT re-ask it as a mystery.

# Required Output Layout
## Role & Drift from Original Intent
One tight paragraph (3–4 sentences, ~60 words) comparing what `HEAD` actually does against the original README / design notes.

## Chesterton's Fences
At most **{budget.max_fences}** items (`### [F1] Short Title (\x60file:line\x60, \x60sha\x60)` — use literal backticks), 1–2 crisp sentences each explaining the concrete past friction that put the guard there.

## Broken Seams & Graveyard
At most **{budget.max_reversals}** items combining historical regressions (`### [R1] ...`) and abandoned approaches/libraries/routes (`### [G1] ...`), 1–2 crisp sentences each so future contributors do not repeat dead ends.

## Couplings & Aged Admissions
2–4 single-line bullets covering key co-change partners and surviving multiline `TODO`/`FIXME`/`ASSUMPTION` clues (including OS/path clues).

{MYSTERIES_DELIMITER}
1–4 unsolved mystery questions (`### [M1] Direct question you would ask the author? (\x60file:line\x60, \x60sha\x60)`), each followed by 1 line of `**Evidence:** ...` and 1 line of `**Hypotheses:** ...` (2–3 sentences max per mystery). Output nothing below `{MYSTERIES_DELIMITER}` if zero genuine mysteries remain.
"""


INDEX_SYSTEM_PROMPT = """\
You are Antiquarian, a software historian writing the **1-Screen Repo Summary ("The History of What")**.

# Strict Length & Voice Rules
- **HARD WORD CAP:** Keep your output strictly between **140 and 240 words total** (a deterministic Drill-Down Map is appended below your prose, keeping the full page under 400 words).
- Direct, unsentimental blameless-postmortem voice. No greeting, no title heading, no "appears to have" / "the evidence suggests" filler.

# Required Sections (Exact Order)
## Pitch vs. HEAD Reality
3–4 sentences summarizing purpose, era/stack, and actual completion state at `HEAD`.

## Movements / Acts
1 concise bullet per structural Act with date range, commit count, and decisive milestones (short SHAs).

## Dramatis Personae
1–2 sentences for each primary architect/maintainer (up to 6 named contributors, summarizing any open-source long tail in 1 sentence) and any vendored upstream author.
"""


def _python_ast_outline(source: str) -> str:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except SyntaxError:
        return ""
    items: list[str] = []
    for node in tree.body:
        end_ln = getattr(node, "end_lineno", node.lineno)
        if isinstance(node, ast.ClassDef):
            methods = [
                f"{m.name}(L{m.lineno})"
                for m in node.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            m_str = f": {', '.join(methods[:14])}" if methods else ""
            if len(methods) > 14:
                m_str += f", +{len(methods) - 14} more"
            items.append(f"- class {node.name} (L{node.lineno}-L{end_ln}){m_str}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            items.append(f"- {prefix} {node.name} (L{node.lineno}-L{end_ln})")
    return "\n".join(items[:40])


def _number_lines(source: str, max_lines: int = 700) -> str:
    raw_lines = source.splitlines()
    numbered = [f"{i:4d} | {ln}" for i, ln in enumerate(raw_lines[:max_lines], 1)]
    if len(raw_lines) > max_lines:
        numbered.append(f"... ({len(raw_lines) - max_lines} more lines elided)")
    return "\n".join(numbered)


def _render_budgeted_head_source(file_path: str, source: str, max_lines: int) -> str:
    safe_source = redact_sensitive_literals(source)
    raw_lines = safe_source.splitlines()
    body = _number_lines(safe_source, max_lines=max_lines)
    if len(raw_lines) <= max_lines or not file_path.endswith(".py"):
        return f"### `{file_path}`\n```\n{body}\n```"
    outline = _python_ast_outline(safe_source)
    if not outline:
        return f"### `{file_path}`\n```\n{body}\n```"
    return (
        f"### `{file_path}` ({len(raw_lines)} lines — full AST symbol map + first {max_lines} lines)\n"
        f"Symbol map:\n{outline}\n```\n{body}\n```"
    )


def _summarize_vendored(repo_path: Path, file_path: str) -> str:
    text = redact_sensitive_literals(_read_head_text(repo_path, file_path))
    head = "\n".join(text.splitlines()[:45])
    return (
        f"### Vendored `{file_path}` ({len(text.splitlines())} lines)\n```\n{head}\n```"
    )


def _summarize_vendored_collection(
    repo_path: Path, vendored_paths: Sequence[str]
) -> list[str]:
    if not vendored_paths:
        return []
    if len(vendored_paths) <= 4:
        return [_summarize_vendored(repo_path, vp) for vp in vendored_paths]
    by_prefix: dict[str, int] = {}
    for vp in vendored_paths:
        parts = vp.split("/")
        prefix = "/".join(parts[:2]) if len(parts) > 2 else parts[0]
        by_prefix[prefix] = by_prefix.get(prefix, 0) + 1
    ranked = sorted(by_prefix.items(), key=lambda kv: (-kv[1], kv[0]))
    bullets = [f"- `{pref}` ({cnt} vendored files)" for pref, cnt in ranked[:10]]
    if len(ranked) > 10:
        bullets.append(f"- *+{len(ranked) - 10} more vendored group(s)*")
    return bullets


def _build_module_user_prompt(
    repo_path: Path,
    module_name: str,
    module_files: tuple[str, ...],
    classification: RepoClassification,
    commits: Sequence[MinedCommit],
    admissions: Sequence[CodeAdmission],
    selected_diffs: Sequence[SelectedDiff],
    pr_records: dict[str, PrIssueRecord],
    oral_answers: Sequence[OralAnswer],
) -> str:
    watched = set(module_files)
    touching = [
        c
        for c in commits
        if any(
            ft.file_path in watched or ft.old_path in watched for ft in c.file_touches
        )
    ]
    co_changes = build_co_changes([c.to_commit_features() for c in commits])

    per_file_cap = max(180, min(600, 1800 // max(1, len(module_files))))
    parts = [
        f"# Module `{module_name}` in `{repo_path.name}`",
        f"Active files: {list(module_files)} ({len(touching)} touching commits)",
        "",
        "## 1. Current HEAD Source (Line-Numbered)",
    ]
    for fp in module_files:
        parts.append(
            _render_budgeted_head_source(
                fp, _read_head_text(repo_path, fp), per_file_cap
            )
        )

    if classification.vendored_code:
        parts.append("\n## 2. Vendored Dependencies in Tree")
        parts.extend(
            _summarize_vendored_collection(repo_path, classification.vendored_code)
        )

    if classification.context_docs:
        parts.append("\n## 3. In-Repo Design Notes & Docs (Excerpts)")
        for dp in classification.context_docs[:6]:
            excerpt = "\n".join(
                redact_sensitive_literals(_read_head_text(repo_path, dp)).splitlines()[
                    :80
                ]
            )
            parts.append(f"### `{dp}`\n```\n{excerpt}\n```")

    if oral_answers:
        parts.append("\n<ORAL_HISTORY_ANSWERS>")
        for ans in oral_answers:
            parts.append(f"## {ans.heading}\n{ans.body}")
        parts.append("</ORAL_HISTORY_ANSWERS>")

    parts.append("\n## 4. Blamed Comment & Docstring Admissions")
    if admissions:
        for adm in admissions:
            parts.append(
                f"- `{adm.file_path}:{adm.line_number}` [{adm.kind}] "
                f"(`{adm.introduced_sha[:8]}`, {adm.introduced_at.date().isoformat()}, "
                f"{adm.introduced_by}): {adm.text}"
            )
    else:
        parts.append("- None")

    parts.append("\n## 5. Co-Change & Test Couplings")
    coupled = [cc for cc in co_changes if cc.file_a in watched or cc.file_b in watched][
        :14
    ]
    for cc in coupled:
        parts.append(f"- `{cc.file_a}` ↔ `{cc.file_b}` ({cc.count} commits)")
    if classification.test_files:
        test_set = set(classification.test_files)
        test_couplings = [
            cc
            for cc in co_changes
            if (cc.file_a in watched and cc.file_b in test_set)
            or (cc.file_b in watched and cc.file_a in test_set)
        ][:8]
        for cc in test_couplings:
            if cc not in coupled:
                parts.append(
                    f"- `{cc.file_a}` ↔ `{cc.file_b}` ({cc.count} commits, test)"
                )

    parts.append("\n## 6. Module Commit Ledger")
    selected_shas = {sel.sha for sel in selected_diffs}
    if len(touching) <= 120:
        ledger_commits = list(enumerate(touching, 1))
    else:
        ranked_idx = sorted(
            range(len(touching)),
            key=lambda i: (
                touching[i].sha in selected_shas,
                i in (0, len(touching) - 1),
                bool(pr_records.get(touching[i].sha)),
                sum(
                    ft.additions + ft.deletions
                    for ft in touching[i].file_touches
                    if ft.file_path in watched or ft.old_path in watched
                ),
            ),
            reverse=True,
        )[:110]
        keep_idx = set(ranked_idx)
        ledger_commits = [(i + 1, touching[i]) for i in sorted(keep_idx)]
        parts.append(
            f"*(Showing {len(ledger_commits)} highest-signal commits out of {len(touching)} touching this module)*"
        )

    for idx, c in ledger_commits:
        stats = ", ".join(
            f"{ft.file_path}(+{ft.additions}/-{ft.deletions})"
            for ft in c.file_touches
            if ft.file_path in watched or ft.old_path in watched
        )
        subj = (c.message.splitlines() or [""])[0].strip()
        pr = pr_records.get(c.sha)
        pr_tag = f" [PR #{pr.pr_number}: {pr.pr_title}]" if pr and pr.pr_number else ""
        parts.append(
            f"{idx}. `{c.sha[:8]}` ({c.timestamp.date().isoformat()}, {c.author}) "
            f"[{stats}]{pr_tag} — {subj}"
        )

    parts.append(f"\n## 7. Top-{len(selected_diffs)} Inflection & Opaque Unified Diffs")
    commit_by_sha = {c.sha: c for c in touching}
    for sel in selected_diffs:
        c = commit_by_sha[sel.sha]
        pr = pr_records.get(sel.sha)
        parts.append(
            f"### `{sel.sha[:8]}` ({c.timestamp.date().isoformat()}) "
            f"reasons={list(sel.reasons)}\nMessage: {c.message}"
        )
        if pr and pr.pr_number:
            parts.append(
                f"PR #{pr.pr_number} ({pr.pr_title}): {(pr.pr_body or '')[:800]}"
            )
            for iss in pr.issues:
                parts.append(
                    f"Closes Issue #{iss.number} ({iss.title}): {iss.body[:600]}"
                )
        remaining_budget = 6000
        for path, patch in sel.file_patches.items():
            if remaining_budget <= 0:
                parts.append(
                    f"#### `{path}` *(diff elided — per-commit budget reached)*"
                )
                continue
            slice_len = min(2500, remaining_budget)
            parts.append(f"#### `{path}`\n```diff\n{patch[:slice_len]}\n```")
            remaining_budget -= min(len(patch), slice_len)

    return "\n".join(parts)


def _compute_digest(*chunks: str) -> str:
    h = hashlib.sha256()
    for ch in chunks:
        h.update(ch.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def _sync_repo_cache(
    repo_path: Path, *, use_cache: bool, fetch_prs: bool, log: Callable[[str], None]
) -> tuple[list[MinedCommit], dict[str, PrIssueRecord]]:
    """Incrementally mine commits and batched PR+Issue records into ``cache.db``."""
    db_path = cache_path_for_repo(repo_path)
    with open_cache(db_path) as conn:
        known = known_mined_shas(conn) if use_cache else set()
        new_commits = mine_repo_history(repo_path, skip_shas=known)
        if new_commits:
            log(f"[mine] caching {len(new_commits)} commit(s)")
            for mc in new_commits:
                put_mined_commit(conn, mc)
        commits = list_mined_commits(conn) if use_cache else new_commits

        # Coalesce display names sharing an email
        email_map = coalesce_by_email((c.author, c.author_email) for c in commits)
        if email_map:
            from dataclasses import replace

            commits = [
                replace(c, author=email_map[c.author_email.lower()])
                if c.author_email.lower() in email_map
                else c
                for c in commits
            ]

        pr_records: dict[str, PrIssueRecord] = {}
        missing_pr_shas: list[str] = []
        for c in commits:
            cached_pr = get_pr_issue_record(conn, c.sha) if use_cache else None
            if cached_pr is not None:
                pr_records[c.sha] = cached_pr
            else:
                missing_pr_shas.append(c.sha)

        gh = detect_github_repo(repo_path) if fetch_prs and missing_pr_shas else None
        if gh:
            log(f"[prs] batch-fetching PRs/issues for {len(missing_pr_shas)} commit(s)")
            fetched = fetch_prs_and_issues_batch(gh[0], gh[1], missing_pr_shas)
            for sha, rec in fetched.items():
                put_pr_issue_record(conn, rec)
                pr_records[sha] = rec

    return commits, pr_records


def _build_index_user_prompt(
    repo_path: Path,
    classification: RepoClassification,
    commits: Sequence[MinedCommit],
    module_guides: dict[str, str],
) -> str:
    features = [c.to_commit_features() for c in commits]
    acts = build_acts(features)
    baselines = build_author_baselines(features)

    lines = [
        f"# Repository `{repo_path.name}` ({len(commits)} commits)",
        f"Modules: { {k: list(v) for k, v in classification.modules.items()} }",
        f"Vendored ({len(classification.vendored_code)}): {list(classification.vendored_code[:12])}",
        f"Skipped boilerplate ({len(classification.boilerplate)}): {list(classification.boilerplate[:12])}",
        "",
        "## Structural Acts & Ground-Truth Milestone Commits Within Each Act",
    ]
    for i, a in enumerate(acts):
        is_last = i == len(acts) - 1
        in_act = [
            c
            for c in commits
            if (
                a.start <= c.timestamp <= a.end
                if is_last
                else a.start <= c.timestamp < a.end
            )
        ]
        # Rank top milestone commits inside this Act by total churn (+ origin/final)
        ranked = sorted(
            in_act,
            key=lambda c: sum(ft.additions + ft.deletions for ft in c.file_touches),
            reverse=True,
        )[:6]
        keep_shas = {c.sha for c in ranked}
        if in_act:
            keep_shas.add(in_act[0].sha)
            keep_shas.add(in_act[-1].sha)
        milestones = [c for c in in_act if c.sha in keep_shas]
        lines.append(
            f"- Act {a.index}: {a.start.date().isoformat()} → {a.end.date().isoformat()} "
            f"({a.commit_count} commits, signals={list(a.signals)})"
        )
        for mc in milestones:
            subj = (mc.message.splitlines() or [""])[0].strip()
            lines.append(
                f"  - `{mc.sha[:8]}` ({mc.timestamp.date().isoformat()}): {subj}"
            )
    lines.append("\n## Contributors")
    ranked_authors = sorted(
        baselines.items(), key=lambda kv: (-kv[1].sample_size, kv[0])
    )
    for name, b in ranked_authors[:8]:
        lines.append(
            f"- {name}: {b.sample_size} commits over {b.tenure_days}d ({b.commit_share:.0%})"
        )
    if len(ranked_authors) > 8:
        tail = ranked_authors[8:]
        tail_commits = sum(b.sample_size for _, b in tail)
        tail_share = sum(b.commit_share for _, b in tail)
        lines.append(
            f"- + {len(tail)} long-tail contributor(s): {tail_commits} commits ({tail_share:.0%})"
        )
    if classification.vendored_code:
        lines.append("\n## Vendored Assets & Libraries")
        lines.extend(
            _summarize_vendored_collection(repo_path, classification.vendored_code)
        )
    for dp in classification.context_docs[:3]:
        excerpt = "\n".join(
            redact_sensitive_literals(_read_head_text(repo_path, dp)).splitlines()[:40]
        )
        lines.append(f"## `{dp}`\n```\n{excerpt}\n```")
    lines.append("\n## Module Role Summaries")
    for mod, guide in module_guides.items():
        first_para = "\n".join(guide.splitlines()[:8])
        lines.append(f"### `{mod}`\n{first_para}")
    return "\n".join(lines)


def _append_index_drilldown_map(
    repo_name: str,
    prose: str,
    classification: RepoClassification,
    module_meta: dict[str, tuple[int, int]],
    mysteries: Sequence[MysteryEntry],
) -> str:
    """Attach deterministic, guaranteed-valid relative links to ``index.md``."""
    lines = [f"# `{repo_name}` — Codebase Summary", "", prose.strip(), ""]
    lines.append("## Drill-Down Field Guides")
    for mod_name, files in classification.modules.items():
        slug = module_slug(mod_name)
        loc, n_commits = module_meta[mod_name]
        sample = ", ".join(f"`{f}`" for f in files[:4])
        if len(files) > 4:
            sample += f" (+{len(files) - 4} more)"
        lines.append(
            f"- **[Module `{mod_name}`](modules/{slug}.md)** — "
            f"{loc} LoC across {sample} ({n_commits} commits)"
        )
    if classification.vendored_code or classification.boilerplate:
        lines.append(
            f"- *Triage skipped standalone essays for "
            f"{len(classification.vendored_code)} vendored and "
            f"{len(classification.boilerplate)} boilerplate/config file(s).*"
        )

    lines.append("")
    lines.append("## Unsolved Mysteries")
    if mysteries:
        for idx, m in enumerate(mysteries[:5], 1):
            lines.append(f"- **[[M{idx}] {m.question}](mysteries.md)**")
        if len(mysteries) > 5:
            lines.append(
                f"- *[+{len(mysteries) - 5} more in `mysteries.md`](mysteries.md)*"
            )
    else:
        lines.append("- [No open mysteries flagged (`mysteries.md`)](mysteries.md)")

    return "\n".join(lines).rstrip() + "\n"


def generate_v2_survey(
    repo_path: str | Path,
    file_paths: Sequence[str] | None = None,
    *,
    use_cache: bool = True,
    fetch_prs: bool = True,
    max_workers: int = 4,
    log: Callable[[str], None] = _noop,
    backend: NarrativeBackend | None = None,
) -> SurveyV2Result:
    """Run Stage-0 triage, Stage-2 module Why guides + mysteries, and Stage-1 index."""
    repo = Path(repo_path).resolve()
    active_backend = backend or DEFAULT_BACKEND
    tracked = list(file_paths) if file_paths is not None else select_files(repo)
    if not tracked:
        raise ValueError("survey requires at least one tracked file")

    commits, pr_records = _sync_repo_cache(
        repo, use_cache=use_cache, fetch_prs=fetch_prs, log=log
    )
    classification = classify_repo_files(repo, tracked, commits)
    oral_answers = load_oral_history_answers(repo)
    ref_dt = commits[-1].timestamp if commits else datetime.now(timezone.utc)

    log(
        f"[triage] {len(tracked)} file(s) → {len(classification.modules)} module(s), "
        f"{len(classification.vendored_code)} vendored, "
        f"{len(classification.context_docs)} doc(s), "
        f"{len(classification.boilerplate)} boilerplate skipped"
    )

    db_path = cache_path_for_repo(repo)
    prepared: dict[str, tuple[str, str, str, int, int]] = {}
    for mod_name, mod_files in classification.modules.items():
        loc = sum(len(_read_head_text(repo, f).splitlines()) for f in mod_files)
        watched = set(mod_files)
        n_mod_commits = sum(
            1
            for c in commits
            if any(
                ft.file_path in watched or ft.old_path in watched
                for ft in c.file_touches
            )
        )
        budget = compute_word_budget(loc, n_mod_commits)
        admissions: list[CodeAdmission] = []
        for f in mod_files:
            admissions.extend(extract_file_admissions(repo, f, reference_dt=ref_dt))
        diffs = select_inflection_diffs(
            repo, mod_files, commits, admissions=admissions, pr_records=pr_records
        )
        sys_p = _build_module_system_prompt(budget)
        usr_p = _build_module_user_prompt(
            repo,
            mod_name,
            mod_files,
            classification,
            commits,
            admissions,
            diffs,
            pr_records,
            oral_answers,
        )
        digest = _compute_digest(sys_p, usr_p)
        prepared[mod_name] = (sys_p, usr_p, digest, loc, n_mod_commits)

    raw_module_outputs: dict[str, str] = {}
    to_synthesize: list[str] = []
    with open_cache(db_path) as conn:
        for mod_name, (_, _, digest, _, _) in prepared.items():
            cached = (
                get_dossier(
                    conn,
                    f"module:{mod_name}",
                    input_digest=digest,
                    prompt_version=PROMPT_VERSION,
                )
                if use_cache
                else None
            )
            if cached is not None:
                log(f"[cache] hit for module '{mod_name}'")
                raw_module_outputs[mod_name] = cached.markdown
            else:
                to_synthesize.append(mod_name)

    calls_made = 0

    def _synth_mod(name: str) -> tuple[str, str]:
        sys_p, usr_p, _, _, _ = prepared[name]
        log(f"[why] synthesizing module '{name}'...")
        return name, active_backend.synthesize(sys_p, usr_p, log=log)

    if len(to_synthesize) <= 1 or max_workers <= 1:
        for name in to_synthesize:
            _, out = _synth_mod(name)
            raw_module_outputs[name] = out
            calls_made += 1
    else:
        workers = min(max_workers, len(to_synthesize))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_synth_mod, name) for name in to_synthesize]
            for fut in as_completed(futs):
                name, out = fut.result()
                raw_module_outputs[name] = out
                calls_made += 1

    with open_cache(db_path) as conn:
        for name in to_synthesize:
            _, _, digest, _, _ = prepared[name]
            put_dossier(
                conn,
                scope_key=f"module:{name}",
                input_digest=digest,
                prompt_version=PROMPT_VERSION,
                markdown=raw_module_outputs[name],
            )

    guide_bodies: dict[str, str] = {}
    all_mysteries: list[MysteryEntry] = []
    per_mod_mysteries: dict[str, list[tuple[int, MysteryEntry]]] = {}
    for mod_name in classification.modules:
        body, entries = split_module_and_mysteries(
            mod_name, raw_module_outputs[mod_name]
        )
        guide_bodies[mod_name] = body
        numbered: list[tuple[int, MysteryEntry]] = []
        for entry in entries:
            all_mysteries.append(entry)
            numbered.append((len(all_mysteries), entry))
        per_mod_mysteries[mod_name] = numbered

    out_root = repo / ".antiquarian"
    modules_dir = out_root / "modules"
    modules_dir.mkdir(parents=True, exist_ok=True)
    expected_slugs = {module_slug(m) for m in guide_bodies}
    for stale_md in modules_dir.glob("*.md"):
        if stale_md.stem not in expected_slugs:
            stale_md.unlink()

    module_paths: dict[str, Path] = {}
    for mod_name, body in guide_bodies.items():
        mod_path = modules_dir / f"{module_slug(mod_name)}.md"
        mod_path.write_text(
            _format_module_document(
                mod_name,
                body,
                per_mod_mysteries[mod_name],
                classification.modules.get(mod_name, ()),
            ),
            encoding="utf-8",
        )
        module_paths[mod_name] = mod_path

    mysteries_path = out_root / "mysteries.md"
    mysteries_path.write_text(
        assemble_mysteries_markdown(repo.name, all_mysteries),
        encoding="utf-8",
    )

    idx_user_prompt = _build_index_user_prompt(
        repo, classification, commits, guide_bodies
    )
    idx_digest = _compute_digest(INDEX_SYSTEM_PROMPT, idx_user_prompt)
    with open_cache(db_path) as conn:
        cached_idx = (
            get_dossier(
                conn,
                "index",
                input_digest=idx_digest,
                prompt_version=PROMPT_VERSION,
            )
            if use_cache
            else None
        )

    if cached_idx is not None:
        log("[cache] hit for repo index")
        idx_prose = cached_idx.markdown
    else:
        log("[what] synthesizing repo summary index...")
        idx_prose = active_backend.synthesize(
            INDEX_SYSTEM_PROMPT, idx_user_prompt, log=log
        )
        calls_made += 1
        with open_cache(db_path) as conn:
            put_dossier(
                conn,
                scope_key="index",
                input_digest=idx_digest,
                prompt_version=PROMPT_VERSION,
                markdown=idx_prose,
            )

    mod_meta = {m: (prepared[m][3], prepared[m][4]) for m in classification.modules}
    index_md = _append_index_drilldown_map(
        repo.name, idx_prose, classification, mod_meta, all_mysteries
    )
    index_path = out_root / "index.md"
    index_path.write_text(index_md, encoding="utf-8")

    log(
        f"[wrote] {index_path}, {len(module_paths)} module guide(s), "
        f"{mysteries_path} ({calls_made} LLM call(s))"
    )
    return SurveyV2Result(
        index_markdown=index_md,
        index_path=index_path,
        module_paths=module_paths,
        mysteries_path=mysteries_path,
        llm_calls_made=calls_made,
    )
