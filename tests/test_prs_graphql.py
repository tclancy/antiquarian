"""Tests for batched GitHub GraphQL PR + linked-Issue enrichment (`antiquarian.prs`)."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

from antiquarian.models import IssueRef, PrIssueRecord
from antiquarian.prs import (
    _build_graphql_commits_query,
    fetch_prs_and_issues_batch,
)


class TestBuildGraphqlCommitsQuery:
    def test_rejects_non_hex_sha_to_prevent_graphql_injection(self) -> None:
        with pytest.raises(ValueError, match="Invalid commit SHA"):
            _build_graphql_commits_query(
                ['abc1234") { __schema { types { name } } } #']
            )

    def test_builds_aliased_commit_lookup_with_closing_issues(self) -> None:
        query, alias_map = _build_graphql_commits_query(
            ["aaaa1111bbbb2222", "cccc3333dddd4444"]
        )
        assert alias_map == {
            "c0": "aaaa1111bbbb2222",
            "c1": "cccc3333dddd4444",
        }
        assert 'c0: object(oid: "aaaa1111bbbb2222")' in query
        assert "associatedPullRequests(first: 1)" in query
        assert "closingIssuesReferences(first: 5)" in query


class TestFetchPrsAndIssuesBatch:
    def test_chunks_requests_and_parses_prs_with_closing_issues(self) -> None:
        sha1 = "1111111111111111"
        sha2 = "2222222222222222"
        sha3 = "3333333333333333"

        chunk1_payload = {
            "data": {
                "repository": {
                    "c0": {
                        "associatedPullRequests": {
                            "nodes": [
                                {
                                    "number": 59,
                                    "title": "Sync Ansible repo before deploy",
                                    "body": "Fixes #58 after stale homelab incident.",
                                    "closingIssuesReferences": {
                                        "nodes": [
                                            {
                                                "number": 58,
                                                "title": "Sandy OAuth env var missing",
                                                "body": "Homelab checkout was 40 commits behind.",
                                            }
                                        ]
                                    },
                                }
                            ]
                        }
                    },
                    "c1": {"associatedPullRequests": {"nodes": []}},
                }
            }
        }
        chunk2_payload = {
            "data": {
                "repository": {
                    "c0": {
                        "associatedPullRequests": {
                            "nodes": [
                                {
                                    "number": 100,
                                    "title": "Remove gardener subsystem",
                                    "body": "Replaces watchdog with post-deploy healthcheck.",
                                    "closingIssuesReferences": {"nodes": []},
                                }
                            ]
                        }
                    }
                }
            }
        }

        responses = [
            subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(chunk1_payload), stderr=""
            ),
            subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(chunk2_payload), stderr=""
            ),
        ]

        with patch("antiquarian.prs.subprocess.run", side_effect=responses) as mock_run:
            records = fetch_prs_and_issues_batch(
                "tclancy", "itguy", [sha1, sha2, sha3], chunk_size=2
            )

        assert mock_run.call_count == 2
        assert records[sha1] == PrIssueRecord(
            sha=sha1,
            pr_number=59,
            pr_title="Sync Ansible repo before deploy",
            pr_body="Fixes #58 after stale homelab incident.",
            issues=(
                IssueRef(
                    number=58,
                    title="Sandy OAuth env var missing",
                    body="Homelab checkout was 40 commits behind.",
                ),
            ),
        )
        # Negative lookup recorded so commit without a PR isn't re-queried later
        assert records[sha2] == PrIssueRecord(
            sha=sha2, pr_number=None, pr_title=None, pr_body=None, issues=()
        )
        assert records[sha3].pr_number == 100

    def test_degrades_gracefully_when_gh_cli_unavailable_or_offline(self) -> None:
        with patch(
            "antiquarian.prs.subprocess.run",
            side_effect=subprocess.CalledProcessError(1, "gh"),
        ):
            assert (
                fetch_prs_and_issues_batch("tclancy", "itguy", ["aaaa1111bbbb2222"])
                == {}
            )
