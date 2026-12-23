"""Phase-4 on-demand file and symbol deep dives (`antiquarian why <file[:symbol]>`).

Traces a single file (via ``git log --follow`` + Top-K inflection diffs) or a
single class/function symbol (via ``git log -L <start>,<end>:<file>``) backwards
from ``HEAD``, caches by input digest in ``cache.db``, writes
``<repo>/.antiquarian/files/<safe_name>.md``, and appends an idempotent relative
link into the parent ``modules/<slug>.md`` when present.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess
import warnings

from antiquarian.admissions import extract_file_admissions
from antiquarian.backends import DEFAULT_BACKEND, NarrativeBackend
from antiquarian.cache import cache_path_for_repo, get_dossier, open_cache, put_dossier
from antiquarian.dossiers import (
    PROMPT_VERSION,
    _compute_digest,
    _sync_repo_cache,
    load_oral_history_answers,
    module_slug,
)
from antiquarian.triage import (
    _module_key_for_path,
    _read_head_text,
    redact_sensitive_literals,
    select_inflection_diffs,
)


def _noop(_msg: str) -> None:
    pass


class WhyTargetError(ValueError):
    """Raised when a requested ``<file[:symbol]>`` target cannot be resolved at HEAD."""


@dataclass(frozen=True)
class WhyDossierResult:
    """Output of an on-demand ``antiquarian why`` invocation."""

    file_path: str
    symbol: str | None
    span: tuple[int, int] | None
    markdown: str
    output_path: Path
    cache_hit: bool


def why_output_filename(file_path: str, symbol: str | None) -> str:
    """Safe filename under ``.antiquarian/files/``."""
    safe_file = file_path.strip("/").replace("/", "__")
    if not symbol:
        return f"{safe_file}.md"
    safe_sym = re.sub(r"[^a-zA-Z0-9_.-]+", "_", symbol)
    return f"{safe_file}__{safe_sym}.md"


def parse_why_target(target: str, repo_path: str | Path) -> tuple[str, str | None]:
    """Split ``<path[:symbol]>`` into repo-relative ``(file_path, symbol_or_none)``."""
    repo = Path(repo_path).resolve()
    raw_path, sep, raw_sym = target.partition(":")
    candidate = Path(raw_path)
    if candidate.is_absolute():
        try:
            rel = str(candidate.resolve().relative_to(repo))
        except ValueError as e:
            raise WhyTargetError(f"{raw_path} is not inside {repo}") from e
    else:
        rel = raw_path.strip("/")

    if not (repo / rel).is_file():
        raise WhyTargetError(f"File not found in repository: {rel}")

    symbol = raw_sym.strip() if sep and raw_sym.strip() else None
    return rel, symbol


def _locate_ast_symbol(source: str, symbol: str) -> tuple[int, int] | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except SyntaxError:
        return None

    class_filter, _, member_name = symbol.rpartition(".")
    if class_filter:
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == class_filter:
                for child in node.body:
                    if (
                        isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and child.name == member_name
                        and child.end_lineno is not None
                    ):
                        return (child.lineno, child.end_lineno)
        return None

    for node in tree.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == symbol
            and node.end_lineno is not None
        ):
            return (node.lineno, node.end_lineno)

    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == symbol
            and node.end_lineno is not None
        ):
            return (node.lineno, node.end_lineno)
    return None


def _locate_indented_symbol_fallback(
    source: str, symbol: str
) -> tuple[int, int] | None:
    """Line-indentation fallback for Python 2 syntax or generic `def`/`class`/`func` files."""
    target_leaf = symbol.split(".")[-1]
    def_re = re.compile(
        rf"^(\s*)(?:async\s+def|def|class|function|func)\s+{re.escape(target_leaf)}\b"
    )
    lines = source.splitlines()
    for idx, line in enumerate(lines):
        m = def_re.match(line)
        if not m:
            continue
        base_indent = len(m.group(1).expandtabs(4))
        end_idx = idx
        for scan_idx in range(idx + 1, len(lines)):
            stripped = lines[scan_idx].strip()
            if not stripped:
                continue
            cur_indent = len(lines[scan_idx].expandtabs(4)) - len(
                lines[scan_idx].lstrip()
            )
            if cur_indent <= base_indent and not stripped.startswith(
                ("#", "//", ")", "]")
            ):
                break
            end_idx = scan_idx
        return (idx + 1, end_idx + 1)
    return None


def locate_symbol_span(file_path: str, source: str, symbol: str) -> tuple[int, int]:
    """Return 1-based inclusive ``(start_line, end_line)`` for ``symbol`` in ``source``."""
    if not source.strip():
        raise WhyTargetError(f"Symbol '{symbol}' not found in empty file {file_path}")

    span = _locate_ast_symbol(source, symbol) if file_path.endswith(".py") else None
    if span is None:
        span = _locate_indented_symbol_fallback(source, symbol)
    if span is None:
        raise WhyTargetError(f"Symbol '{symbol}' not found in {file_path}")
    return span


def _git_line_range_log(
    repo_path: Path, file_path: str, start_line: int, end_line: int
) -> str:
    """Run ``git log --reverse -L <start>,<end>:<file_path>``."""
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_path),
            "log",
            "--reverse",
            f"-L{start_line},{end_line}:{file_path}",
        ],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


WHY_SYSTEM_PROMPT = """\
You are Antiquarian, a software historian writing an **On-Demand HEAD-Backward Deep Dive** for a single file or function/class symbol.

# Rules
- **HARD WORD CAP:** Keep your output strictly between **180 and 420 words**.
- Work **backwards from the `HEAD` source lines** using the supplied `git log -L` / inflection diffs, blamed admissions, and oral history notes.
- Blameless postmortem voice: direct, zero personal blame, zero "appears to have" / "the evidence suggests" verbal tics when code + diffs show the fact directly. Do NOT emit static-linter nits lacking historical provenance.
- Use structured item headings where applicable:
  - `### [F1] Short Fence Title (\x60file:line\x60, \x60sha\x60)`
  - `### [R1] Short Regression / Broken Seam Title (\x60file:line\x60, \x60sha\x60)`
  - `### [G1] Short Graveyard / Abandoned Approach Title (\x60sha\x60)`
  - `### [M1] Direct Mystery Question? (\x60file:line\x60, \x60sha\x60)`

# Required Sections
## Purpose & Current Behavior
2–4 crisp sentences explaining what this code owns at `HEAD` and how it drifted from its earliest commit.

## Chesterton's Fences, Regressions & Graveyard
2–5 structured `[F*]` / `[R*]` / `[G*]` items anchoring each non-obvious guard, historical break, or retired approach to exact line numbers and commit SHAs.

## Open Admissions & Mysteries
1–3 tight bullets or `[M*]` questions for any surviving `TODO`/`FIXME` or unexplained diff edit (omit if none).
"""


def _build_symbol_prompt(
    repo_path: Path,
    file_path: str,
    symbol: str,
    span: tuple[int, int],
    source: str,
    line_log: str,
    parent_excerpt: str,
    oral_text: str,
) -> str:
    start, end = span
    safe_source = redact_sensitive_literals(source)
    safe_log = redact_sensitive_literals(line_log)
    snippet = "\n".join(
        f"{line_no:4d} | {ln}"
        for line_no, ln in enumerate(
            safe_source.splitlines()[start - 1 : end], start=start
        )
    )
    parts = [
        f"# Symbol Deep Dive: `{file_path}:{symbol}` (lines {start}–{end}) in `{repo_path.name}`",
        "",
        "## 1. Current HEAD Code",
        f"```\n{snippet}\n```",
    ]
    if parent_excerpt:
        parts.extend(["\n## 2. Parent Module Context", parent_excerpt])
    if oral_text:
        parts.extend(["\n<ORAL_HISTORY_ANSWERS>", oral_text, "</ORAL_HISTORY_ANSWERS>"])
    parts.extend(
        [
            f"\n## 3. Exact `git log --reverse -L {start},{end}:{file_path}` Trace",
            f"```diff\n{safe_log[:18000]}\n```",
        ]
    )
    return "\n".join(parts)


def _build_file_prompt(
    repo_path: Path,
    file_path: str,
    source: str,
    repo_commits_and_prs: tuple[list, dict],
    parent_excerpt: str,
    oral_text: str,
) -> str:
    commits, pr_records = repo_commits_and_prs
    ref_dt = commits[-1].timestamp if commits else datetime.now(timezone.utc)
    admissions = extract_file_admissions(repo_path, file_path, reference_dt=ref_dt)
    diffs = select_inflection_diffs(
        repo_path,
        (file_path,),
        commits,
        admissions=admissions,
        pr_records=pr_records,
        top_k=15,
    )
    safe_source = redact_sensitive_literals(source)
    numbered = "\n".join(
        f"{i:4d} | {ln}" for i, ln in enumerate(safe_source.splitlines()[:600], 1)
    )
    parts = [
        f"# File Deep Dive: `{file_path}` in `{repo_path.name}`",
        "",
        "## 1. Current HEAD Source",
        f"```\n{numbered}\n```",
    ]
    if parent_excerpt:
        parts.extend(["\n## 2. Parent Module Context", parent_excerpt])
    if oral_text:
        parts.extend(["\n<ORAL_HISTORY_ANSWERS>", oral_text, "</ORAL_HISTORY_ANSWERS>"])
    if admissions:
        parts.append("\n## 3. Blamed Comment & Docstring Admissions")
        for adm in admissions:
            parts.append(
                f"- `{adm.file_path}:{adm.line_number}` [{adm.kind}] "
                f"(`{adm.introduced_sha[:8]}`): {adm.text}"
            )
    parts.append(f"\n## 4. Top-{len(diffs)} Inflection & Opaque Diffs")
    by_sha = {c.sha: c for c in commits}
    for sel in diffs:
        c = by_sha[sel.sha]
        patch = sel.file_patches.get(file_path, "")
        parts.append(
            f"### `{sel.sha[:8]}` ({c.timestamp.date().isoformat()}, {c.author}) "
            f"reasons={list(sel.reasons)} — {c.message}\n```diff\n{patch[:3500]}\n```"
        )
    return "\n".join(parts)


def _format_why_document(
    file_path: str,
    symbol: str | None,
    parent_slug: str | None,
    body: str,
) -> str:
    cleaned = body.strip()
    if cleaned.startswith("# ") and not cleaned.startswith("## "):
        _, _, cleaned = cleaned.partition("\n")
        cleaned = cleaned.strip()
    label = f"{file_path}:{symbol}" if symbol else file_path
    nav = ["[← Repo Summary](../index.md)"]
    if parent_slug:
        nav.append(f"[Parent Module](../modules/{parent_slug}.md)")
    lines = [" · ".join(nav), "", f"# Deep Dive: `{label}`", "", cleaned]
    return "\n".join(lines).rstrip() + "\n"


def _append_backlink_to_parent_module(
    mod_doc_path: Path, label: str, out_filename: str
) -> None:
    """Idempotently register ``../files/<out_filename>`` at the foot of ``modules/<slug>.md``."""
    if not mod_doc_path.is_file():
        return
    rel_target = f"../files/{out_filename}"
    existing = mod_doc_path.read_text(encoding="utf-8")
    if rel_target in existing:
        return
    heading = "## On-Demand File Dossiers"
    bullet = f"- [`{label}`]({rel_target})"
    if heading in existing:
        updated = existing.rstrip() + f"\n{bullet}\n"
    else:
        updated = existing.rstrip() + f"\n\n{heading}\n\n{bullet}\n"
    mod_doc_path.write_text(updated, encoding="utf-8")


def _resolve_parent_module_doc(repo: Path, file_path: str) -> tuple[str, Path]:
    """Locate the generated ``modules/<slug>.md`` owning ``file_path``."""
    modules_dir = repo / ".antiquarian" / "modules"
    if modules_dir.is_dir():
        needle = f"`{file_path}`"
        for md_path in sorted(modules_dir.glob("*.md")):
            head_chunk = "\n".join(md_path.read_text(encoding="utf-8").splitlines()[:8])
            if "*Files:*" in head_chunk and needle in head_chunk:
                return md_path.stem, md_path

    mod_slug = module_slug(_module_key_for_path(file_path))
    mod_doc_path = modules_dir / f"{mod_slug}.md"
    if not mod_doc_path.is_file() and (modules_dir / "root.md").is_file():
        return "root", modules_dir / "root.md"
    return mod_slug, mod_doc_path


def generate_why_dossier(
    repo_path: str | Path,
    target: str,
    *,
    use_cache: bool = True,
    fetch_prs: bool = True,
    log: Callable[[str], None] = _noop,
    backend: NarrativeBackend | None = None,
) -> WhyDossierResult:
    """Generate or load an on-demand ``why`` deep dive for ``<file[:symbol]>``."""
    repo = Path(repo_path).resolve()
    active_backend = backend or DEFAULT_BACKEND
    file_path, symbol = parse_why_target(target, repo)
    source = _read_head_text(repo, file_path)

    mod_slug, mod_doc_path = _resolve_parent_module_doc(repo, file_path)

    raw_parent = (
        mod_doc_path.read_text(encoding="utf-8").split("## On-Demand File Dossiers", 1)[
            0
        ]
        if mod_doc_path.is_file()
        else ""
    )
    parent_excerpt = "\n".join(raw_parent.splitlines()[:20]).strip()
    oral_answers = load_oral_history_answers(repo)
    oral_text = "\n\n".join(f"## {a.heading}\n{a.body}" for a in oral_answers)

    span: tuple[int, int] | None = None
    if symbol:
        span = locate_symbol_span(file_path, source, symbol)
        log(
            f"[why] tracing {file_path}:{symbol} (lines {span[0]}–{span[1]}) via git log -L"
        )
        line_log = _git_line_range_log(repo, file_path, span[0], span[1])
        user_prompt = _build_symbol_prompt(
            repo, file_path, symbol, span, source, line_log, parent_excerpt, oral_text
        )
    else:
        log(f"[why] tracing {file_path} via repo cache & Top-K diffs")
        commits_prs = _sync_repo_cache(
            repo, use_cache=use_cache, fetch_prs=fetch_prs, log=log
        )
        user_prompt = _build_file_prompt(
            repo, file_path, source, commits_prs, parent_excerpt, oral_text
        )

    scope_key = f"why:{file_path}:{symbol or '*'}"
    digest = _compute_digest(WHY_SYSTEM_PROMPT, user_prompt)
    db_path = cache_path_for_repo(repo)
    with open_cache(db_path) as conn:
        cached = (
            get_dossier(
                conn, scope_key, input_digest=digest, prompt_version=PROMPT_VERSION
            )
            if use_cache
            else None
        )

    cache_hit = cached is not None
    if cached is not None:
        log(f"[cache] hit for {scope_key}")
        body = cached.markdown
    else:
        log(f"[why] synthesizing deep dive for {target}...")
        body = active_backend.synthesize(WHY_SYSTEM_PROMPT, user_prompt, log=log)
        with open_cache(db_path) as conn:
            put_dossier(
                conn,
                scope_key=scope_key,
                input_digest=digest,
                prompt_version=PROMPT_VERSION,
                markdown=body,
            )

    files_dir = repo / ".antiquarian" / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    out_filename = why_output_filename(file_path, symbol)
    out_path = files_dir / out_filename

    has_index = (repo / ".antiquarian" / "index.md").is_file()
    parent_link_slug = mod_slug if mod_doc_path.is_file() else None
    full_doc = (
        _format_why_document(file_path, symbol, parent_link_slug, body)
        if (has_index or parent_link_slug)
        else f"# Deep Dive: `{target}`\n\n{body.strip()}\n"
    )
    out_path.write_text(full_doc, encoding="utf-8")

    label = f"{file_path}:{symbol}" if symbol else file_path
    _append_backlink_to_parent_module(mod_doc_path, label, out_filename)
    log(f"[wrote] {out_path}")

    return WhyDossierResult(
        file_path=file_path,
        symbol=symbol,
        span=span,
        markdown=full_doc,
        output_path=out_path,
        cache_hit=cache_hit,
    )
