"""Tests for normalized v2 SQLite cache tables (`commits`, `file_touches`, `prs_issues`, `dossiers`)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from antiquarian.cache import (
    get_commit,
    get_dossier,
    get_mined_commit,
    get_pr_issue_record,
    known_mined_shas,
    list_mined_commits,
    open_cache,
    put_commit,
    put_dossier,
    put_mined_commit,
    put_pr_issue_record,
)
from antiquarian.models import (
    CommitFeatures,
    FileTouch,
    IssueRef,
    MinedCommit,
    PrIssueRecord,
)


def _sample_mined_commit(
    sha: str = "abc1234567890",
    ts: datetime = datetime(2026, 6, 1, 15, 30, tzinfo=timezone.utc),
) -> MinedCommit:
    return MinedCommit(
        id="01J00000000000000000000001",
        sha=sha,
        author="Tom Clancy",
        author_email="tclancy@example.com",
        timestamp=ts,
        hour_of_day=15,
        day_of_week=0,
        message="feat: split dispatcher and schema",
        file_touches=(
            FileTouch(file_path="src/config.py", additions=24, deletions=3),
            FileTouch(
                file_path="src/deploy.py",
                additions=81,
                deletions=12,
                old_path="src/old_deploy.py",
            ),
        ),
        is_revert=False,
        binge_minutes=14,
    )


class TestNormalizedCommitsAndTouches:
    def test_put_and_get_mined_commit_preserves_distinct_per_file_stats(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "cache.db"
        mc = _sample_mined_commit()

        with open_cache(db) as conn:
            put_mined_commit(conn, mc)
            loaded = get_mined_commit(conn, mc.sha)
            known = known_mined_shas(conn)

        assert loaded == mc
        assert known == {mc.sha}
        assert loaded is not None
        by_path = {ft.file_path: ft for ft in loaded.file_touches}
        assert by_path["src/config.py"].additions == 24
        assert by_path["src/deploy.py"].additions == 81
        assert by_path["src/deploy.py"].old_path == "src/old_deploy.py"

    def test_list_mined_commits_returns_chronological_order(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "cache.db"
        later = _sample_mined_commit(
            sha="bbb22222",
            ts=datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc),
        )
        earlier = _sample_mined_commit(
            sha="aaa11111",
            ts=datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc),
        )

        with open_cache(db) as conn:
            put_mined_commit(conn, later)
            put_mined_commit(conn, earlier)
            ordered = list_mined_commits(conn)

        assert [c.sha for c in ordered] == ["aaa11111", "bbb22222"]
        assert len(ordered[0].file_touches) == 2

    def test_coexists_with_legacy_v1_commit_features(self, tmp_path: Path) -> None:
        db = tmp_path / "cache.db"
        legacy = CommitFeatures(
            id="legacy-1",
            git_sha="abc1234567890",
            jj_change_id=None,
            jj_commit_id=None,
            author="Tom",
            author_email="t@example.com",
            timestamp=datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
            hour_of_day=12,
            day_of_week=4,
            message="legacy row",
            files_changed=["a.py"],
            additions=5,
            deletions=1,
            pr_number=None,
            pr_body=None,
        )
        mc = _sample_mined_commit()
        with open_cache(db) as conn:
            put_commit(conn, legacy, "a.py")
            put_mined_commit(conn, mc)
            got_legacy = get_commit(conn, "abc1234567890", "a.py")
            got_v2 = get_mined_commit(conn, "abc1234567890")

        assert got_legacy == legacy
        assert got_v2 == mc


class TestPrsIssuesAndDossiers:
    def test_pr_issue_record_roundtrip(self, tmp_path: Path) -> None:
        db = tmp_path / "cache.db"
        mc = _sample_mined_commit()
        record = PrIssueRecord(
            sha=mc.sha,
            pr_number=42,
            pr_title="Split config and deploy",
            pr_body="Separates schema validation from command execution.",
            issues=(
                IssueRef(
                    number=39,
                    title="Circular import on startup",
                    body="Importing deploy from __init__ fails.",
                ),
            ),
        )
        with open_cache(db) as conn:
            put_mined_commit(conn, mc)
            put_pr_issue_record(conn, record)
            loaded = get_pr_issue_record(conn, mc.sha)

        assert loaded == record

    def test_dossier_digest_and_version_matching(self, tmp_path: Path) -> None:
        db = tmp_path / "cache.db"
        with open_cache(db) as conn:
            put_dossier(
                conn,
                scope_key="module:root",
                input_digest="digest-v1",
                prompt_version=1,
                markdown="## Role\nCached guide.",
            )
            hit = get_dossier(
                conn,
                "module:root",
                input_digest="digest-v1",
                prompt_version=1,
            )
            stale_digest = get_dossier(
                conn,
                "module:root",
                input_digest="digest-v2",
                prompt_version=1,
            )
            stale_version = get_dossier(
                conn,
                "module:root",
                input_digest="digest-v1",
                prompt_version=2,
            )

        assert hit is not None
        assert hit.markdown == "## Role\nCached guide."
        assert stale_digest is None
        assert stale_version is None
