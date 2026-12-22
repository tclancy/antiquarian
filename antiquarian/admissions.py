"""Multiline comment and docstring admission extractor (`TODO`/`FIXME`/`HACK`/`XXX`/`ASSUMPTION`).

Fixes two failure modes in v1's regex line-scanner (`antiquarian/todos.py`):
1. Non-comment string literals (such as ``SYSTEM_PROMPT`` in ``narrative.py``) are
   excluded via Python's ``tokenize`` / ``ast`` docstring inspection and quote-stripping
   on non-Python sources.
2. Multiline admissions inside docstrings and contiguous ``#`` / ``//`` comment
   blocks are preserved up to the next blank line or next marker rather than
   truncated at the first newline.
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import io
from pathlib import Path
import re
import subprocess
import tokenize
import warnings

from antiquarian.models import CodeAdmission

_ADMISSION_RE = re.compile(
    r"^\s*(?:@)?(TODO|FIXME|HACK|XXX|ASSUMPTION)\b\s*[:\-—]?\s*(.*)",
    re.IGNORECASE,
)
_QUOTED_SPAN_RE = re.compile(r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')""")


def _regex_triple_quote_docstrings(source: str) -> list[tuple[int, str]]:
    """Fallback docstring finder for Python 2 files that fail Python 3 ``ast.parse``."""
    pattern = re.compile(
        r"(?:^\s*(?:def|class)\s+[^\n]+:\s*\n|\A(?:#[^\n]*\n|\s*\n)*)"
        r'\s*("""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\')',
        re.MULTILINE,
    )
    out: list[tuple[int, str]] = []
    for m in pattern.finditer(source):
        lineno = source.count("\n", 0, m.start(1)) + 1
        out.append((lineno, m.group(1)[3:-3]))
    return out


def _python_docstring_blocks(source: str) -> list[tuple[int, str]]:
    """Return ``(start_line, docstring_text)`` for real module/class/function docstrings."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except SyntaxError:
        return _regex_triple_quote_docstrings(source)

    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        if (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            expr = node.body[0]
            out.append((expr.lineno, expr.value.value))
    return out


def _group_adjacent_lines(lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Merge comment lines on consecutive row numbers into contiguous blocks."""
    if not lines:
        return []
    blocks: list[tuple[int, list[str]]] = []
    start, prev, acc = lines[0][0], lines[0][0], [lines[0][1]]
    for row, text in lines[1:]:
        if row == prev + 1:
            acc.append(text)
            prev = row
        else:
            blocks.append((start, acc))
            start, prev, acc = row, row, [text]
    blocks.append((start, acc))
    return [(s, "\n".join(chunk)) for s, chunk in blocks]


def _python_comment_blocks(source: str) -> list[tuple[int, str]]:
    """Extract contiguous ``#`` comment blocks using ``tokenize`` (skips string literals)."""
    normalized = source.replace("\r\n", "\n").replace("\r", "\n")
    raw: list[tuple[int, str]] = []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            for tok_type, tok_str, (srow, _), _, _ in tokenize.generate_tokens(
                io.StringIO(normalized).readline
            ):
                if tok_type == tokenize.COMMENT:
                    raw.append((srow, tok_str.lstrip("#").strip()))
    except (tokenize.TokenError, IndentationError, SyntaxError, UnicodeError):
        # Partial tokens collected prior to an unclosed EOF string/paren remain valid.
        pass
    return _group_adjacent_lines(raw)


def _generic_comment_blocks(source: str) -> list[tuple[int, str]]:
    """Extract contiguous ``//`` or ``#`` comments from non-Python files after stripping quotes."""
    raw: list[tuple[int, str]] = []
    for row, line in enumerate(source.splitlines(), start=1):
        scrubbed = _QUOTED_SPAN_RE.sub("", line)
        for marker in ("//", "#"):
            idx = scrubbed.find(marker)
            if idx != -1:
                # Slice from the last occurrence in the original line matching the comment tail
                orig_idx = line.rfind(marker)
                raw.append((row, line[orig_idx + len(marker) :].strip()))
                break
    return _group_adjacent_lines(raw)


def parse_admissions_from_text(
    file_path: str, source: str
) -> list[tuple[str, int, str]]:
    """Pure parser returning ``(kind, line_number, multiline_text)`` from comments & docstrings."""
    blocks: list[tuple[int, str]] = []
    if file_path.endswith(".py"):
        blocks.extend(_python_comment_blocks(source))
        blocks.extend(_python_docstring_blocks(source))
    else:
        blocks.extend(_generic_comment_blocks(source))

    found: list[tuple[str, int, str]] = []
    for base_line, block in sorted(blocks, key=lambda b: b[0]):
        lines = block.splitlines()
        for offset, line in enumerate(lines):
            m = _ADMISSION_RE.match(line)
            if not m:
                continue
            kind = m.group(1).upper()
            lead = m.group(2).strip()
            parts = [lead] if lead else []
            for follow in lines[offset + 1 :]:
                stripped = follow.strip()
                if not stripped or _ADMISSION_RE.match(stripped):
                    break
                parts.append(stripped)
            found.append((kind, base_line + offset, " ".join(parts).strip()))
    return found


def _read_head_file(repo_path: Path, file_path: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_path), "show", f"HEAD:{file_path}"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, UnicodeDecodeError):
        return None
    return res.stdout


def _blame_line(
    repo_path: Path, file_path: str, line_number: int
) -> tuple[str, str, datetime] | None:
    try:
        res = subprocess.run(
            [
                "git",
                "-C",
                str(repo_path),
                "blame",
                "--porcelain",
                f"-L{line_number},{line_number}",
                "--",
                file_path,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        return None

    lines = res.stdout.splitlines()
    if not lines:
        return None
    sha = lines[0].split()[0]
    author = "unknown"
    ts: datetime | None = None
    for ln in lines[1:]:
        if ln.startswith("author "):
            author = ln[len("author ") :]
        elif ln.startswith("author-time "):
            try:
                ts = datetime.fromtimestamp(int(ln.split()[1]), tz=timezone.utc)
            except ValueError:
                pass
    return (sha, author, ts) if ts is not None else None


def extract_file_admissions(
    repo_path: str | Path,
    file_path: str,
    *,
    reference_dt: datetime | None = None,
) -> list[CodeAdmission]:
    """Extract blamed multiline admissions from ``file_path`` at ``HEAD``."""
    repo = Path(repo_path)
    source = _read_head_file(repo, file_path)
    if source is None:
        return []

    ref = reference_dt or datetime.now(timezone.utc)
    results: list[CodeAdmission] = []
    for kind, line_no, text in parse_admissions_from_text(file_path, source):
        blame = _blame_line(repo, file_path, line_no)
        if blame is None:
            continue
        sha, author, introduced_at = blame
        age_days = max(0, (ref - introduced_at).days)
        results.append(
            CodeAdmission(
                file_path=file_path,
                kind=kind,
                line_number=line_no,
                text=text,
                introduced_sha=sha,
                introduced_by=author,
                introduced_at=introduced_at,
                age_days=age_days,
            )
        )
    return results
