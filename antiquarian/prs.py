"""Fetch PR descriptions for commits via the gh CLI."""

from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import json
import re
import subprocess
from pathlib import Path

from antiquarian.models import CommitFeatures, IssueRef, PrIssueRecord


def parse_github_repo_url(url: str) -> tuple[str, str] | None:
    """Return ``(owner, name)`` parsed from a GitHub remote URL, or ``None``."""
    m = re.search(r"github\.com[:/]([^/]+)/([^/.]+?)(?:\.git)?/?$", url)
    if not m:
        return None
    return m.group(1), m.group(2)


def detect_github_repo(repo_path: str | Path) -> tuple[str, str] | None:
    """Return ``(owner, name)`` of the GitHub repo at ``repo_path``'s origin remote, or ``None``."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        return None
    return parse_github_repo_url(result.stdout.strip())


def pr_for_commit(owner: str, repo: str, commit_sha: str) -> tuple[int, str] | None:
    """Return ``(pr_number, pr_body)`` for the PR that merged ``commit_sha``, or ``None``."""
    try:
        result = subprocess.run(
            [
                "gh",
                "api",
                f"repos/{owner}/{repo}/commits/{commit_sha}/pulls",
                "--jq",
                ".[0]",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None

    output = result.stdout.strip()
    if not output or output == "null":
        return None
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    number = data.get("number")
    body = data.get("body") or ""
    if number is None:
        return None
    return int(number), body


def enrich_with_pr(features: CommitFeatures, owner: str, repo: str) -> CommitFeatures:
    """Return a copy of ``features`` with PR fields populated if a PR is found."""
    if features.git_sha is None:
        return features
    pr = pr_for_commit(owner, repo, features.git_sha)
    if pr is None:
        return features
    pr_number, pr_body = pr
    return dataclasses.replace(features, pr_number=pr_number, pr_body=pr_body)


# --- Batched GraphQL PR + linked-Issue enrichment (v2) ---------------------

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _build_graphql_commits_query(
    shas: Sequence[str],
) -> tuple[str, dict[str, str]]:
    """Build an aliased GraphQL query fetching PRs and closing Issues for ``shas``."""
    alias_map: dict[str, str] = {}
    fragments: list[str] = []
    for idx, sha in enumerate(shas):
        if not _HEX_SHA_RE.match(sha):
            raise ValueError(f"Invalid commit SHA for GraphQL lookup: {sha!r}")
        alias = f"c{idx}"
        alias_map[alias] = sha
        fragments.append(
            f'    {alias}: object(oid: "{sha}") {{\n'
            "      ... on Commit {\n"
            "        associatedPullRequests(first: 1) {\n"
            "          nodes {\n"
            "            number\n"
            "            title\n"
            "            body\n"
            "            closingIssuesReferences(first: 5) {\n"
            "              nodes { number title body }\n"
            "            }\n"
            "          }\n"
            "        }\n"
            "      }\n"
            "    }"
        )
    body = "\n".join(fragments)
    query = (
        "query($owner: String!, $name: String!) {\n"
        "  repository(owner: $owner, name: $name) {\n"
        f"{body}\n"
        "  }\n"
        "}"
    )
    return query, alias_map


def _parse_commit_pr_node(sha: str, commit_obj: dict | None) -> PrIssueRecord:
    """Convert one GraphQL ``Commit`` alias payload into a ``PrIssueRecord``."""
    pr_nodes = ((commit_obj or {}).get("associatedPullRequests") or {}).get(
        "nodes"
    ) or []
    pr = next((n for n in pr_nodes if isinstance(n, dict) and n.get("number")), None)
    if pr is None:
        return PrIssueRecord(
            sha=sha, pr_number=None, pr_title=None, pr_body=None, issues=()
        )

    issue_nodes = ((pr.get("closingIssuesReferences") or {}).get("nodes")) or []
    issues = tuple(
        IssueRef(
            number=int(inode["number"]),
            title=str(inode.get("title") or ""),
            body=str(inode.get("body") or ""),
        )
        for inode in issue_nodes
        if isinstance(inode, dict) and inode.get("number") is not None
    )
    return PrIssueRecord(
        sha=sha,
        pr_number=int(pr["number"]),
        pr_title=str(pr.get("title") or ""),
        pr_body=str(pr.get("body") or ""),
        issues=issues,
    )


def _parse_graphql_batch_response(
    payload: dict, alias_map: dict[str, str]
) -> dict[str, PrIssueRecord]:
    repo_data = ((payload.get("data") or {}).get("repository")) or {}
    if not isinstance(repo_data, dict):
        return {}
    return {
        sha: _parse_commit_pr_node(sha, repo_data.get(alias))
        for alias, sha in alias_map.items()
    }


def fetch_prs_and_issues_batch(
    owner: str,
    repo: str,
    shas: Sequence[str],
    *,
    chunk_size: int = 50,
    timeout_seconds: int = 30,
) -> dict[str, PrIssueRecord]:
    """Fetch PR descriptions and closing Issues for ``shas`` via batched GraphQL."""
    unique_shas = list(dict.fromkeys(s for s in shas if s))
    if not unique_shas or chunk_size <= 0:
        return {}

    records: dict[str, PrIssueRecord] = {}
    for start in range(0, len(unique_shas), chunk_size):
        chunk = unique_shas[start : start + chunk_size]
        query, alias_map = _build_graphql_commits_query(chunk)
        try:
            res = subprocess.run(
                [
                    "gh",
                    "api",
                    "graphql",
                    "-F",
                    f"owner={owner}",
                    "-F",
                    f"name={repo}",
                    "-f",
                    f"query={query}",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=timeout_seconds,
            )
            payload = json.loads(res.stdout)
        except (
            FileNotFoundError,
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            json.JSONDecodeError,
        ):
            return records
        if isinstance(payload, dict):
            records.update(_parse_graphql_batch_response(payload, alias_map))
    return records
