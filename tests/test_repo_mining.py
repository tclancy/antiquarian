"""Tests for single-pass repository mining (`mine_repo_history`) and property invariants."""

from __future__ import annotations

from pathlib import Path
import subprocess

from hypothesis import assume, example, given
from hypothesis import strategies as st

from antiquarian.admissions import parse_admissions_from_text
from antiquarian.cache import get_mined_commit, open_cache, put_mined_commit
from antiquarian.mining import _parse_numstat_path, mine_repo_history
from antiquarian.models import FileTouch, MinedCommit


def _git(repo: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    import os

    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return res.stdout.strip()


class TestSinglePassRepoMining:
    def test_mines_multi_file_commits_once_with_per_file_churn_and_renames(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Tom Clancy")
        _git(repo, "config", "user.email", "tclancy@example.com")

        (repo / "comix.conf").write_text("[basics]\nport=8080\n", encoding="utf-8")
        (repo / "server.py").write_text(
            "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n", encoding="utf-8"
        )
        _git(repo, "add", ".")
        _git(
            repo,
            "commit",
            "-m",
            "Initial scaffold",
            env_extra={"GIT_COMMITTER_DATE": "2026-01-01T10:00:00+00:00"},
        )

        _git(repo, "mv", "comix.conf", "comix.conf.example")
        (repo / "server.py").write_text("a = 1\nb = 20\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(
            repo,
            "commit",
            "-m",
            "Rename config and trim server",
            env_extra={"GIT_COMMITTER_DATE": "2026-01-01T10:12:00+00:00"},
        )
        second_sha = _git(repo, "rev-parse", "HEAD")

        commits = mine_repo_history(repo)
        assert len(commits) == 2

        first, second = commits
        first_touches = {ft.file_path: ft for ft in first.file_touches}
        assert first_touches["comix.conf"].additions == 2
        assert first_touches["server.py"].additions == 5

        second_touches = {ft.file_path: ft for ft in second.file_touches}
        assert second.sha == second_sha
        assert second.binge_minutes == 12
        assert second_touches["comix.conf.example"].old_path == "comix.conf"
        assert second_touches["comix.conf.example"].additions == 0
        assert second_touches["server.py"].additions == 1
        assert second_touches["server.py"].deletions == 4

        # Incremental skip_shas skips already-cached commits while keeping uncached ones
        incremental = mine_repo_history(repo, skip_shas={first.sha})
        assert [c.sha for c in incremental] == [second.sha]


_safe_seg = st.from_regex(r"[a-zA-Z0-9_.-]{1,15}", fullmatch=True)


@given(
    prefix=st.lists(_safe_seg, max_size=2),
    old_name=_safe_seg,
    new_name=_safe_seg,
    suffix=st.lists(_safe_seg, max_size=2),
)
def test_prop_parse_numstat_brace_rename_roundtrip(
    prefix: list[str], old_name: str, new_name: str, suffix: list[str]
) -> None:
    assume(old_name != new_name)
    pre = "/".join(prefix) + ("/" if prefix else "")
    suf = ("/" if suffix else "") + "/".join(suffix)
    raw = f"{pre}{{{old_name} => {new_name}}}{suf}"
    new_path, old_path = _parse_numstat_path(raw)
    assert new_path == f"{pre}{new_name}{suf}"
    assert old_path == f"{pre}{old_name}{suf}"


@given(source=st.text(max_size=600))
@example(source="\r\x80")
def test_prop_parse_admissions_never_crashes(source: str) -> None:
    result = parse_admissions_from_text("fuzz.py", source)
    assert isinstance(result, list)
    for kind, line_no, text in result:
        assert isinstance(kind, str) and len(kind) > 0
        assert line_no >= 1
        assert isinstance(text, str)


@given(
    sha=st.from_regex(r"[0-9a-f]{12,40}", fullmatch=True),
    add_a=st.integers(min_value=0, max_value=10_000),
    del_a=st.integers(min_value=0, max_value=10_000),
    msg=st.text(
        alphabet=st.characters(
            blacklist_characters="\x00", blacklist_categories=("Cs",)
        ),
        max_size=300,
    ),
)
def test_prop_cache_mined_commit_roundtrip(
    tmp_path_factory, sha: str, add_a: int, del_a: int, msg: str
) -> None:
    from datetime import datetime, timezone

    db = tmp_path_factory.mktemp("prop_cache") / "cache.db"
    mc = MinedCommit(
        id="01JPROP0000000000000000001",
        sha=sha,
        author="Prop Author",
        author_email="prop@example.com",
        timestamp=datetime(2026, 4, 1, 8, 0, tzinfo=timezone.utc),
        hour_of_day=8,
        day_of_week=2,
        message=msg,
        file_touches=(
            FileTouch(file_path="pkg/mod.py", additions=add_a, deletions=del_a),
        ),
        is_revert=False,
        binge_minutes=None,
    )
    with open_cache(db) as conn:
        put_mined_commit(conn, mc)
        loaded = get_mined_commit(conn, sha)
    assert loaded == mc
