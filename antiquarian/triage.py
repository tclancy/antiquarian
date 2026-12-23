"""Stage-0 deterministic file triage, proportional word budgets, and Top-K diff selection."""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from math import sqrt
import os
from pathlib import Path
import re
import subprocess
from typing import Literal
import warnings

from antiquarian.models import CodeAdmission, MinedCommit, PrIssueRecord

_BOILERPLATE_NAMES = frozenset(
    {
        ".gitignore",
        ".gitattributes",
        ".gitmodules",
        ".mailmap",
        ".editorconfig",
        ".pre-commit-config.yaml",
        ".flake8",
        ".coveragerc",
        ".readthedocs.yaml",
        "readthedocs.yml",
        "cname",
        "py.typed",
        "uv.lock",
        "poetry.lock",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "cargo.toml",
        "package.json",
        "tsconfig.json",
        "mkdocs.yml",
        "mkdocs.yaml",
        "tox.ini",
        "makefile",
        "noxfile.py",
        "dependabot.yml",
        "dependabot.yaml",
        "codeowners",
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
_STATIC_MARKUP_SUFFIXES = (".html", ".htm", ".css", ".svg", ".less", ".scss")
_CODE_SOURCE_SUFFIXES = (
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".go",
    ".rs",
    ".rb",
    ".java",
    ".swift",
    ".c",
    ".cc",
    ".cpp",
    ".h",
)
_BOILERPLATE_DIRS = frozenset(
    {
        ".idea",
        ".vscode",
        "_build",
        "sphinx",
        "migrations",
        "south_migrations",
        "fixtures",
        "live_responses",
    }
)
_VENDOR_PATH_SEGMENTS = frozenset(
    {
        "vendor",
        "vendors",
        "node_modules",
        "bower_components",
        "third_party",
        "third-party",
        "grappelli",
        "tinymce",
        "jqplot",
        "fancybox",
        "helpdesk",
    }
)
_CONTEXT_DOC_PREFIXES = (
    "readme",
    "notes",
    "todo",
    "changelog",
    "history",
    "design",
    "contributing",
    "security",
    "code_of_conduct",
    "architecture",
)
_AUTHOR_DECL_RE = re.compile(r"""^__author__\s*=\s*['"]([^'"]+)['"]""", re.MULTILINE)
_COPYRIGHT_HEADER_RE = re.compile(
    r"(?:Copyright\s*\(c\)\s*[0-9,\s-]+\s*|@author\s+)([A-Z][A-Za-z0-9 ._-]{3,40})"
)
_SENSITIVE_ASSIGN_RE = re.compile(
    r"(^[+-]?\s*[A-Za-z0-9_]*(?:SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|AWS_KEY|AWS_ID|ACCESS_KEY|PRIVATE_KEY|AUTH_TOKEN|ACCESS_TOKEN)[A-Za-z0-9_]*\s*[:=]\s*)(['\"])([^'\"\n]{4,})\2",
    re.IGNORECASE | re.MULTILINE,
)
_ISSUE_MENTION_RE = re.compile(r"(?:^|\s)#\d+\b")
_EXPLICIT_REVERT_RE = re.compile(
    r'^(?:Revert "|revert:\s)|Reverts? commit [0-9a-f]{7,}',
    re.IGNORECASE | re.MULTILINE,
)
_REL_IMPORT_FALLBACK_RE = re.compile(
    r"""(?:from|import)\s+['"]\./([A-Za-z0-9_-]+)""", re.MULTILINE
)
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
    test_files: tuple[str, ...] = ()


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


def redact_sensitive_literals(text: str) -> str:
    """Replace literal RHS values of credential-shaped assignments with a placeholder."""
    return _SENSITIVE_ASSIGN_RE.sub(r"\1\2[REDACTED_BY_ANTIQUARIAN]\2", text)


def _has_vendor_segment(file_path: str) -> bool:
    parts = file_path.lower().split("/")
    if any(p in _VENDOR_PATH_SEGMENTS for p in parts[:-1]):
        # Keep app-owned templates/helpdesk HTML in boilerplate rather than vendored code
        return parts[0] != "templates"
    return False


def _is_boilerplate_file(file_path: str, content: str) -> bool:
    parts = file_path.lower().split("/")
    name = parts[-1]
    if any(p in _BOILERPLATE_DIRS for p in parts[:-1]):
        return True
    if parts[0] == ".github":
        if len(parts) > 1 and parts[1] in {"workflows", "issue_template", "actions"}:
            return True
        if name.startswith("pull_request_template"):
            return True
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
    if _has_vendor_segment(file_path):
        return False
    parts = file_path.lower().split("/")
    if any(p in _BOILERPLATE_DIRS for p in parts[:-1]):
        return False
    name = parts[-1]
    stem = os.path.splitext(name)[0]
    if parts[0] == ".github" and (
        (len(parts) > 1 and parts[1] == "issue_template")
        or name.startswith("pull_request_template")
    ):
        return False
    if parts[0] in {"docs", "doc"} and name.endswith((".md", ".rst", ".txt")):
        return True
    return stem in _CONTEXT_DOC_PREFIXES or name.startswith(_CONTEXT_DOC_PREFIXES)


def _is_test_file(file_path: str) -> bool:
    parts = file_path.lower().split("/")
    name = parts[-1]
    test_dirs = {
        "tests",
        "test",
        "__tests__",
        "spec",
        "testfiles",
        "test_files",
        "testdata",
        "test_data",
    }
    if parts[0] in test_dirs or any(p in test_dirs for p in parts[:-1]):
        return True
    return (
        name == "tests.py"
        or name.startswith("test_")
        or name.endswith(
            ("_test.py", "_test.go", ".test.ts", ".test.js", ".spec.ts", ".spec.js")
        )
    )


def _is_vendored_file(
    file_path: str, content: str, commits: Sequence[MinedCommit]
) -> bool:
    lower_path = file_path.lower()
    name = os.path.basename(lower_path)
    if _has_vendor_segment(file_path):
        return True
    if name.endswith((".min.js", ".min.css", ".pack.js")) or name.startswith("jquery"):
        return True
    lines = content.splitlines()
    if name.endswith((".js", ".css")) and any(len(ln) > 500 for ln in lines[:30]):
        return True

    touching = [
        c for c in commits if any(ft.file_path == file_path for ft in c.file_touches)
    ]
    git_authors = {c.author.lower() for c in touching}
    declared = _AUTHOR_DECL_RE.search(content)
    if declared and touching:
        decl_lower = declared.group(1).lower()
        if not any(a in decl_lower or decl_lower in a for a in git_authors):
            return True

    header_sample = "\n".join(lines[:35])
    copy_m = _COPYRIGHT_HEADER_RE.search(header_sample)
    if copy_m and touching and name.endswith((".js", ".css")):
        owner = copy_m.group(1).strip().lower()
        if not any(a in owner or owner in a for a in git_authors):
            return True

    if len(touching) == 1 and len(commits) >= 5 and len(lines) >= 200:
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


def _extract_sibling_imports(
    pkg: str, flat_files: Sequence[str], file_sources: dict[str, str]
) -> dict[str, set[str]]:
    stem_to_file = {Path(f).stem: f for f in flat_files}
    imports: dict[str, set[str]] = defaultdict(set)
    for fp in flat_files:
        src = file_sources.get(fp, "")
        if fp.endswith(".py"):
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", SyntaxWarning)
                    tree = ast.parse(src)
            except SyntaxError:
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if not isinstance(node, ast.ImportFrom):
                        continue
                    if node.level == 1 and node.module:
                        t = stem_to_file.get(node.module.split(".")[0])
                        if t and t != fp:
                            imports[fp].add(t)
                    elif node.level == 1 and not node.module:
                        for alias in node.names:
                            t = stem_to_file.get(alias.name)
                            if t and t != fp:
                                imports[fp].add(t)
                    elif (
                        node.level == 0
                        and node.module
                        and node.module.startswith(f"{pkg}.")
                    ):
                        t = stem_to_file.get(node.module.split(".")[1])
                        if t and t != fp:
                            imports[fp].add(t)
                continue
        for match in _REL_IMPORT_FALLBACK_RE.finditer(src):
            t = stem_to_file.get(match.group(1))
            if t and t != fp:
                imports[fp].add(t)
    return imports


def _unique_cluster_label(
    pkg: str, cluster: Sequence[str], locs: dict[str, int], taken: set[str]
) -> str:
    by_size = sorted(cluster, key=lambda f: (-locs[f], f))
    stems = [
        Path(f).stem.lstrip("_") or "init"
        for f in by_size
        if Path(f).stem not in {"__init__", "__version__"}
    ] or ["init"]
    total = max(1, sum(locs[f] for f in cluster))
    base = (
        f"{pkg}/{stems[0]}"
        if (locs[by_size[0]] / total >= 0.55 or len(stems) == 1)
        else f"{pkg}/{stems[0]}-{stems[1]}"
    )
    candidate = base
    idx = 2
    while candidate in taken:
        candidate = f"{base}-{idx}"
        idx += 1
    taken.add(candidate)
    return candidate


def _cluster_flat_siblings(
    pkg: str,
    flat_files: Sequence[str],
    file_sources: dict[str, str],
    locs: dict[str, int],
    commits: Sequence[MinedCommit],
) -> dict[str, tuple[str, ...]]:
    imports = _extract_sibling_imports(pkg, flat_files, file_sources)
    deg: dict[str, int] = defaultdict(int)
    for a, targets in imports.items():
        for b in targets:
            deg[a] += 1
            deg[b] += 1

    flat_set = set(flat_files)
    sha_sets: dict[str, set[str]] = defaultdict(set)
    for c in commits:
        touched = [ft.file_path for ft in c.file_touches if ft.file_path in flat_set]
        if 1 <= len(touched) <= 6:
            for fp in touched:
                sha_sets[fp].add(c.sha)

    def pair_aff(a: str, b: str) -> float:
        imp = 0.0
        denom = sqrt(max(1, deg[a]) * max(1, deg[b]))
        if b in imports[a]:
            imp += 1.0 / denom
        if a in imports[b]:
            imp += 1.0 / denom
        sa, sb = sha_sets[a], sha_sets[b]
        co = (
            (len(sa & sb) / sqrt(len(sa) * len(sb)))
            if (sa and sb and (sa & sb))
            else 0.0
        )
        return 2.5 * imp + co

    clusters: list[list[str]] = [[f] for f in sorted(flat_files)]

    def c_loc(c: Sequence[str]) -> int:
        return sum(locs[f] for f in c)

    def c_aff(c1: Sequence[str], c2: Sequence[str]) -> float:
        return sum(pair_aff(a, b) for a in c1 for b in c2) / (len(c1) * len(c2))

    while True:
        best_sc, best_pair = 0.02, None
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                if len(clusters[i]) + len(clusters[j]) > 6:
                    continue
                if c_loc(clusters[i]) + c_loc(clusters[j]) > 2600:
                    continue
                sc = c_aff(clusters[i], clusters[j])
                if sc > best_sc:
                    best_sc, best_pair = sc, (i, j)
        if best_pair is None:
            break
        i, j = best_pair
        clusters[i] = sorted(clusters[i] + clusters[j])
        clusters.pop(j)

    # Fold small remnants into their highest-affinity (or smallest) neighbor under 3200 LoC / 7 files
    changed = True
    while changed and len(clusters) > 1:
        changed = False
        for i, c in enumerate(list(clusters)):
            if c_loc(c) >= 350 and not (len(c) == 1 and c_loc(c) < 420):
                continue
            candidates = [
                (c_aff(c, other), -c_loc(other), j)
                for j, other in enumerate(clusters)
                if i != j
                and c_loc(c) + c_loc(other) <= 3200
                and len(c) + len(other) <= 7
            ]
            if not candidates:
                continue
            best_aff, _, best_j = max(candidates)
            if best_aff > 0 or len(c) == 1 or c_loc(c) < 250:
                lo, hi = min(i, best_j), max(i, best_j)
                clusters[lo] = sorted(clusters[lo] + clusters[hi])
                clusters.pop(hi)
                changed = True
                break

    taken: set[str] = set()
    return {
        _unique_cluster_label(pkg, c, locs, taken): tuple(sorted(c)) for c in clusters
    }


def partition_package_files(
    pkg: str,
    file_sources: dict[str, str],
    commits: Sequence[MinedCommit],
) -> dict[str, tuple[str, ...]]:
    """Subdivide an oversized single-package module by subpackage and import/co-change affinity."""
    if not file_sources:
        return {}
    locs = {fp: len(src.splitlines()) for fp, src in file_sources.items()}
    total_loc = sum(locs.values())
    if total_loc <= 450 or (len(file_sources) <= 8 and total_loc <= 2400):
        return {pkg: tuple(sorted(file_sources))}

    prefix = f"{pkg}/"
    raw_subpkgs: dict[str, list[str]] = defaultdict(list)
    flat_files: list[str] = []
    for fp in sorted(file_sources):
        rel = fp[len(prefix) :] if fp.startswith(prefix) else fp
        if "/" in rel:
            sub = rel.split("/", 1)[0]
            raw_subpkgs[f"{pkg}/{sub}"].append(fp)
        else:
            flat_files.append(fp)

    subpkgs: dict[str, list[str]] = {}
    for sub_k, sub_v in sorted(raw_subpkgs.items()):
        sub_loc = sum(locs[f] for f in sub_v)
        if len(sub_v) >= 2 or sub_loc >= 250:
            subpkgs[sub_k] = sub_v
        else:
            flat_files.extend(sub_v)

    result: dict[str, tuple[str, ...]] = {
        sub_k: tuple(sorted(sub_v)) for sub_k, sub_v in sorted(subpkgs.items())
    }
    if not flat_files:
        return result
    if len(flat_files) <= 6 and sum(locs[f] for f in flat_files) <= 2400:
        taken = set(result.keys())
        lbl = (
            pkg if not subpkgs else _unique_cluster_label(pkg, flat_files, locs, taken)
        )
        result[lbl] = tuple(sorted(flat_files))
        return dict(sorted(result.items()))

    clustered = _cluster_flat_siblings(pkg, flat_files, file_sources, locs, commits)
    for k, v in clustered.items():
        key = k if k not in result else f"{k}-core"
        result[key] = v
    return dict(sorted(result.items()))


def classify_repo_files(
    repo_path: str | Path,
    files: Sequence[str],
    commits: Sequence[MinedCommit],
) -> RepoClassification:
    """Partition tracked files into boilerplate, context docs, vendored, tests, and active modules."""
    repo = Path(repo_path)
    boilerplate: list[str] = []
    context_docs: list[str] = []
    vendored: list[str] = []
    test_files: list[str] = []
    by_module: dict[str, list[str]] = defaultdict(list)
    sources: dict[str, str] = {}

    has_code_files = any(fp.lower().endswith(_CODE_SOURCE_SUFFIXES) for fp in files)

    for fp in sorted(files):
        content = _read_head_text(repo, fp)
        sources[fp] = content
        lower_fp = fp.lower()
        if _is_context_doc(fp):
            context_docs.append(fp)
        elif _is_boilerplate_file(fp, content):
            boilerplate.append(fp)
        elif _is_vendored_file(fp, content, commits):
            vendored.append(fp)
        elif _is_test_file(fp):
            test_files.append(fp)
        elif has_code_files and (
            lower_fp.endswith(_STATIC_MARKUP_SUFFIXES)
            or lower_fp.startswith("templates/")
        ):
            boilerplate.append(fp)
        else:
            by_module[_module_key_for_path(fp)].append(fp)

    # Demote tiny wrapper-only script folders when real production modules exist
    for helper_dir in ("scripts", "bin", "tools"):
        if helper_dir in by_module and len(by_module) > 1:
            h_files = by_module[helper_dir]
            h_locs = [len(sources[f].splitlines()) for f in h_files]
            if sum(h_locs) < 250 and max(h_locs, default=0) < 60:
                boilerplate.extend(by_module.pop(helper_dir))

    # Fold ultra-tiny 1-file <=25-LoC non-code container/config folders into deploy or root
    if len(by_module) > 1 and ("deploy" in by_module or "root" in by_module):
        for mod_k in list(by_module.keys()):
            if mod_k in {"root", "deploy"} or len(by_module[mod_k]) != 1:
                continue
            only_fp = by_module[mod_k][0]
            if not only_fp.lower().endswith(_CODE_SOURCE_SUFFIXES) and (
                len(sources[only_fp].splitlines()) <= 25
            ):
                dest = "deploy" if "deploy" in by_module else "root"
                by_module[dest].extend(by_module.pop(mod_k))

    # Fallback: if a repo contains exclusively test files, keep them as an active module
    if not by_module and test_files:
        for tf in test_files:
            by_module[_module_key_for_path(tf)].append(tf)
        test_files = []

    partitioned: dict[str, tuple[str, ...]] = {}
    for mod_key, mod_fps in sorted(by_module.items()):
        mod_sources = {fp: sources[fp] for fp in mod_fps}
        if mod_key == "root":
            partitioned[mod_key] = tuple(sorted(mod_fps))
        else:
            partitioned.update(partition_package_files(mod_key, mod_sources, commits))

    return RepoClassification(
        boilerplate=tuple(sorted(boilerplate)),
        context_docs=tuple(sorted(context_docs)),
        vendored_code=tuple(sorted(vendored)),
        modules=dict(sorted(partitioned.items())),
        test_files=tuple(sorted(test_files)),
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
    is_issue_linked = bool(
        (pr_record and pr_record.issues) or _ISSUE_MENTION_RE.search(commit.message)
    )
    if _EXPLICIT_REVERT_RE.search(commit.message):
        score += 80.0
        reasons.append("revert")
    elif commit.is_revert and total <= 80:
        score += 35.0
        reasons.append("revert")
    if dels >= 20:
        score += 75.0
        reasons.append("high-delete")
    if sd_churn > 0 and (total - mean_churn) / sd_churn > 1.5:
        score += 65.0
        reasons.append("churn-outlier")
    if is_issue_linked:
        score += 50.0
        reasons.append("issue-linked")
    if (
        len(commit.file_touches) > 12
        and not is_origin
        and not is_latest
        and not is_issue_linked
    ):
        score -= 35.0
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
        patches[path] = redact_sensitive_literals(out)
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
