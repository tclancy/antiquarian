"""Tests for Phase-4 on-demand deep dives (`antiquarian why <file[:symbol]>`)."""

from __future__ import annotations

from pathlib import Path
import subprocess

from hypothesis import given
from hypothesis import strategies as st
import pytest
from typer.testing import CliRunner

from antiquarian.cli import app
from antiquarian.dossiers import generate_v2_survey
from antiquarian.why import (
    WhyTargetError,
    generate_why_dossier,
    locate_symbol_span,
    parse_why_target,
    why_output_filename,
)

runner = CliRunner()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


class TestLocateSymbolSpan:
    def test_locates_python3_top_level_and_method_via_ast(self) -> None:
        src = (
            "import os\n\n"
            "class CBRResource:\n"
            "    def request_root(self):\n"
            "        return 'root'\n\n"
            "    def _open_issue_file(self, path):\n"
            "        if not path:\n"
            "            return None\n"
            "        return [path]\n\n"
            "def setup():\n"
            "    return True\n"
        )
        assert locate_symbol_span("server.py", src, "_open_issue_file") == (7, 10)
        assert locate_symbol_span("server.py", src, "CBRResource._open_issue_file") == (
            7,
            10,
        )
        assert locate_symbol_span("server.py", src, "CBRResource") == (3, 10)
        assert locate_symbol_span("server.py", src, "setup") == (12, 13)

    def test_locates_python2_method_via_indentation_fallback(self) -> None:
        py2_src = (
            "class CBRResource:\n"
            "    def _open_issue_file(self, path):\n"
            "        try:\n"
            '            print "opening", path\n'
            "        except IOError, e:\n"
            "            return None\n"
            "        return [path]\n\n"
            "    def _filter(self, names):\n"
            "        return names\n"
        )
        start, end = locate_symbol_span("server.py", py2_src, "_open_issue_file")
        assert start == 2
        assert end == 7

    def test_raises_clean_error_when_symbol_missing(self) -> None:
        with pytest.raises(WhyTargetError, match="no_such_fn"):
            locate_symbol_span("server.py", "def real_fn():\n    pass\n", "no_such_fn")

    @given(source=st.text(max_size=400))
    def test_prop_locate_symbol_only_returns_valid_bounds_or_target_error(
        self, source: str
    ) -> None:
        try:
            start, end = locate_symbol_span("fuzz.py", source, "target_fn")
            assert 1 <= start <= end <= max(1, len(source.splitlines()))
        except WhyTargetError:
            pass


class TestParseTargetAndFilename:
    def test_parses_file_and_optional_symbol(self, tmp_path: Path) -> None:
        (tmp_path / "pkg").mkdir()
        f = tmp_path / "pkg" / "mod.py"
        f.write_text("x = 1\n", encoding="utf-8")

        assert parse_why_target("pkg/mod.py", tmp_path) == ("pkg/mod.py", None)
        assert parse_why_target("pkg/mod.py:MyClass.run", tmp_path) == (
            "pkg/mod.py",
            "MyClass.run",
        )
        assert (
            why_output_filename("server.py", "_open_issue_file")
            == "server.py___open_issue_file.md"
        )


class _StubWhyBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.last_usage = {"num_turns": 1, "input_tokens": 150, "output_tokens": 90}

    def synthesize(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        timeout_seconds: int = 300,
        log=lambda _m: None,
    ) -> str:
        self.calls.append((system_prompt, user_prompt))
        return (
            "## Purpose & Current Behavior\n"
            "Extracts `.cbz` archives into `temporary_storage/`.\n\n"
            "## Chesterton's Fences & Traps\n"
            "### [R1] Overwritten return value (`server.py:5`, `deadbeef`)\n"
            "Builds `paths` then returns error list.\n"
        )


class TestGenerateWhyDossierAndCli:
    def test_symbol_deep_dive_uses_git_log_L_caches_and_backlinks_module(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(
            "ANTIQUARIAN_CACHE_ARCHIVE", str(tmp_path / "archive_caches")
        )
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Tom Clancy")
        _git(repo, "config", "user.email", "tclancy@example.com")

        (repo / "server.py").write_text(
            "def helper():\n    return 1\n\n"
            "def _open_issue_file(path):\n"
            "    paths = [path]\n"
            "    return paths\n",
            encoding="utf-8",
        )
        _git(repo, "add", "server.py")
        _git(repo, "commit", "-m", "Add working cbz extraction")

        (repo / "server.py").write_text(
            "def helper():\n    return 1\n\n"
            "def _open_issue_file(path):\n"
            "    paths = [path]\n"
            "    return ['Could not extract']\n",
            encoding="utf-8",
        )
        _git(repo, "add", "server.py")
        _git(repo, "commit", "-m", "PEP8 cleanup")

        # Seed a parent module guide via generate_v2_survey first
        stub = _StubWhyBackend()
        generate_v2_survey(repo, backend=stub, fetch_prs=False)
        calls_after_survey = len(stub.calls)

        # Run symbol-level `why`
        why_res = generate_why_dossier(
            repo,
            "server.py:_open_issue_file",
            backend=stub,
            fetch_prs=False,
        )
        assert len(stub.calls) == calls_after_survey + 1
        assert why_res.output_path.name == "server.py___open_issue_file.md"
        assert why_res.output_path.is_file()

        # Prompt passed git log -L history including both the working & broken return lines
        _, why_prompt = stub.calls[-1]
        assert "return paths" in why_prompt
        assert "Could not extract" in why_prompt

        # Parent module doc gained a valid relative link to ../files/server.py___open_issue_file.md
        mod_doc = (repo / ".antiquarian" / "modules" / "root.md").read_text(
            encoding="utf-8"
        )
        assert "../files/server.py___open_issue_file.md" in mod_doc
        resolved = (
            (repo / ".antiquarian" / "modules")
            / "../files/server.py___open_issue_file.md"
        ).resolve()
        assert resolved.is_file()

        # Second invocation hits digest cache (0 new LLM calls) and doesn't duplicate link
        generate_why_dossier(
            repo,
            "server.py:_open_issue_file",
            backend=stub,
            fetch_prs=False,
        )
        assert len(stub.calls) == calls_after_survey + 1
        mod_doc_after = (repo / ".antiquarian" / "modules" / "root.md").read_text(
            encoding="utf-8"
        )
        assert mod_doc_after.count("../files/server.py___open_issue_file.md") == 1

        # CLI `antiquarian why` hits cache cleanly and prints dossier
        from unittest.mock import patch

        with patch("antiquarian.cli._resolve_backend", return_value=stub):
            cli_res = runner.invoke(
                app,
                ["why", "server.py:_open_issue_file", "--repo", str(repo), "--no-prs"],
            )
        assert cli_res.exit_code == 0
        assert "Overwritten return value" in cli_res.stdout
