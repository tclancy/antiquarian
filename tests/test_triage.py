"""Unit and property tests for Stage-0 file triage and proportional word budgets."""

from __future__ import annotations

from pathlib import Path
import subprocess

from hypothesis import given
from hypothesis import strategies as st

from antiquarian.mining import mine_repo_history
from antiquarian.triage import (
    classify_repo_files,
    compute_word_budget,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


class TestClassifyRepoFiles:
    def test_boilerplate_context_vendor_and_modules_partition_cleanly(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Tom Clancy")
        _git(repo, "config", "user.email", "tclancy@example.com")

        # Boilerplate candidates
        (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        (repo / "LICENSE").write_text("MIT\n", encoding="utf-8")
        (repo / "CNAME").write_text("docs.example.com\n", encoding="utf-8")
        (repo / "requirements.txt").write_text("httpx>=0.27\n", encoding="utf-8")
        (repo / "comix.conf.example").write_text("[basics]\n", encoding="utf-8")
        (repo / "template.html").write_text("<html>{{body}}</html>\n", encoding="utf-8")
        (repo / "App.xcodeproj").mkdir()
        (repo / "App.xcodeproj" / "project.pbxproj").write_text(
            "// !$*UTF8*$!\n{}\n", encoding="utf-8"
        )

        # Package layout: empty __init__.py vs non-empty __init__.py + py.typed
        (repo / "src" / "alpha").mkdir(parents=True)
        (repo / "src" / "alpha" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "src" / "alpha" / "py.typed").write_text("", encoding="utf-8")
        (repo / "src" / "alpha" / "core.py").write_text(
            "def run():\n    return 1\n", encoding="utf-8"
        )

        (repo / "src" / "beta").mkdir(parents=True)
        (repo / "src" / "beta" / "__init__.py").write_text(
            '"""Public facade with real logic."""\nDEFAULT_TIMEOUT = 30\n',
            encoding="utf-8",
        )
        (repo / "src" / "beta" / "worker.py").write_text(
            "def work():\n    return 2\n", encoding="utf-8"
        )

        # Context docs
        (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        (repo / "notes.txt").write_text("Design scratchpad\n", encoding="utf-8")
        (repo / "docs").mkdir()
        (repo / "docs" / "architecture.md").write_text("# Arch\n", encoding="utf-8")

        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "initial commit")

        # Add 4 more small commits so repo has >= 5 commits for bulk-drop vendor detection
        for i in range(4):
            (repo / "src" / "alpha" / "core.py").write_text(
                f"def run():\n    return {i + 2}\n", encoding="utf-8"
            )
            _git(repo, "add", "src/alpha/core.py")
            _git(repo, "commit", "-m", f"iter {i}")

        # Vendored via __author__ mismatch
        (repo / "src" / "alpha" / "rar.py").write_text(
            '__author__ = "Stephan Sokolow"\nclass RarFile:\n    pass\n',
            encoding="utf-8",
        )
        _git(repo, "add", "src/alpha/rar.py")
        _git(repo, "commit", "-m", "vendor rar.py")

        # Vendored via 220-line single bulk-drop commit
        bulk_lines = "\n".join(f"CONST_{i} = {i}" for i in range(220)) + "\n"
        (repo / "src" / "beta" / "iana_table.py").write_text(
            bulk_lines, encoding="utf-8"
        )
        _git(repo, "add", "src/beta/iana_table.py")
        _git(repo, "commit", "-m", "import iana table")

        tracked = (
            subprocess.run(
                ["git", "-C", str(repo), "ls-files"],
                check=True,
                capture_output=True,
                text=True,
            )
            .stdout.strip()
            .splitlines()
        )
        commits = mine_repo_history(repo)
        classified = classify_repo_files(repo, tracked, commits)

        assert set(classified.boilerplate) == {
            ".gitignore",
            "App.xcodeproj/project.pbxproj",
            "CNAME",
            "LICENSE",
            "comix.conf.example",
            "requirements.txt",
            "src/alpha/__init__.py",
            "src/alpha/py.typed",
            "template.html",
        }
        assert set(classified.context_docs) == {
            "README.md",
            "docs/architecture.md",
            "notes.txt",
        }
        assert set(classified.vendored_code) == {
            "src/alpha/rar.py",
            "src/beta/iana_table.py",
        }
        assert classified.modules == {
            "src/alpha": ("src/alpha/core.py",),
            "src/beta": ("src/beta/__init__.py", "src/beta/worker.py"),
        }


class TestProportionalWordBudgets:
    def test_tier_boundaries_match_spec(self) -> None:
        small_by_loc = compute_word_budget(active_loc=452, module_commit_count=36)
        assert small_by_loc.tier == "small"
        assert (small_by_loc.min_words, small_by_loc.max_words) == (250, 450)

        small_by_commits = compute_word_budget(active_loc=1200, module_commit_count=15)
        assert small_by_commits.tier == "small"
        assert small_by_commits.max_words == 450

        medium = compute_word_budget(active_loc=1500, module_commit_count=45)
        assert medium.tier == "medium"
        assert (medium.min_words, medium.max_words) == (450, 750)

        large = compute_word_budget(active_loc=5000, module_commit_count=120)
        assert large.tier == "large"
        assert (large.min_words, large.max_words) == (750, 1100)

    @given(
        loc_a=st.integers(min_value=0, max_value=20_000),
        loc_delta=st.integers(min_value=0, max_value=20_000),
        commits_a=st.integers(min_value=0, max_value=2_000),
        commits_delta=st.integers(min_value=0, max_value=2_000),
    )
    def test_prop_budget_is_bounded_and_monotonic(
        self, loc_a: int, loc_delta: int, commits_a: int, commits_delta: int
    ) -> None:
        b1 = compute_word_budget(loc_a, commits_a)
        b2 = compute_word_budget(loc_a + loc_delta, commits_a + commits_delta)
        assert 250 <= b1.min_words < b1.max_words <= 1100
        assert b2.max_words >= b1.max_words
        assert b2.max_fences >= b1.max_fences
