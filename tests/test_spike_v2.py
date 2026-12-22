"""Unit tests for the Google AI backends and v2 Why-Dossier spike."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from antiquarian.backends import (
    AgyPBackend,
    BackendError,
    GeminiAPIBackend,
    GoogleAIBackend,
    _parse_agy_json_output,
    get_backend,
)
from antiquarian.spike_v2 import (
    _extract_admissions_from_source,
    classify_repo_files,
    mine_repo_commits,
    run_v2_spike,
)


class TestGoogleAIBackends:
    def test_google_ai_resolves_to_agy_when_no_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        backend = get_backend("google-ai")
        assert isinstance(backend, GoogleAIBackend)
        assert isinstance(backend.delegate(), AgyPBackend)

    def test_google_ai_resolves_to_gemini_api_when_key_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        backend = get_backend("google-ai")
        assert isinstance(backend, GoogleAIBackend)
        assert isinstance(backend.delegate(), GeminiAPIBackend)

    def test_parse_agy_json_output_extracts_response_and_usage(self) -> None:
        payload = json.dumps(
            {
                "status": "SUCCESS",
                "response": "# Heading\nBody text\n",
                "num_turns": 1,
                "usage": {
                    "input_tokens": 1200,
                    "output_tokens": 350,
                    "thinking_tokens": 200,
                },
            }
        )
        text, usage = _parse_agy_json_output(payload)
        assert text == "# Heading\nBody text"
        assert usage["num_turns"] == 1
        assert usage["input_tokens"] == 1200
        assert usage["output_tokens"] == 350

    def test_parse_agy_json_output_raises_on_non_success(self) -> None:
        payload = json.dumps({"status": "ERROR", "response": ""})
        with pytest.raises(BackendError, match="non-success"):
            _parse_agy_json_output(payload)

    def test_agy_backend_passes_attached_print_flag_in_isolated_cwd(self) -> None:
        backend = AgyPBackend(model="gemini-4-neon-high", agy_bin="/usr/local/bin/agy")
        fake_stdout = json.dumps(
            {
                "status": "SUCCESS",
                "response": "## Result",
                "num_turns": 1,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        )
        with patch("antiquarian.backends.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=fake_stdout, stderr=""
            )
            out = backend.synthesize("sys rules", "---leading-dash prompt")

        assert out == "## Result"
        called_cmd = mock_run.call_args.args[0]
        assert "--disable-slash-commands" in called_cmd
        assert any(arg.startswith("--print=") for arg in called_cmd)
        assert backend.last_usage["input_tokens"] == 10


class TestAdmissionExtraction:
    def test_captures_multiline_docstring_todo_and_ignores_string_literals(
        self,
    ) -> None:
        source = '''\
"""Module docstring."""

SYSTEM_PROMPT = """
Treat TODO/FIXME annotations as ADMISSIONS — do not strip # FIXME lines.
"""

def add_match(self):
    """Add match to collection.

    TODO: The problem with this folder-as-title logic is that it depends
    on walk order under E:\\Comics\\Indies\\Nexus.
    """
    # TODO: check config before logging
    # and support quiet mode
    x = "FIXME: this is a normal string literal, NOT a comment!"
    return x
'''
        admissions = _extract_admissions_from_source("server.py", source)
        texts = [text for _, _, text in admissions]
        assert len(admissions) == 2
        assert any("E:\\Comics\\Indies\\Nexus" in t for t in texts)
        assert any(
            "check config before logging and support quiet mode" in t for t in texts
        )
        assert not any("ADMISSIONS" in t or "normal string literal" in t for t in texts)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


class TestSpikePipeline:
    def test_triage_skips_boilerplate_detects_vendor_and_bounds_llm_calls(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "sample_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Tom Clancy")
        _git(repo, "config", "user.email", "tclancy@example.com")

        (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        (repo / "comix.conf.example").write_text(
            "[basics]\nport=8080\n", encoding="utf-8"
        )
        (repo / "requirements.txt").write_text("Twisted==12.0\n", encoding="utf-8")
        (repo / "template.html").write_text("<html>%(body)s</html>\n", encoding="utf-8")
        (repo / "notes.txt").write_text("Concept: return JSON\n", encoding="utf-8")
        (repo / "server.py").write_text(
            "def serve():\n    # TODO: cache recent archive in memory\n    return 'html'\n",
            encoding="utf-8",
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "Initial scaffold")

        (repo / "rar.py").write_text(
            '"""Pure python rar header parser."""\n__author__ = "Stephan Sokolow"\n'
            "class RarFile:\n    pass\n",
            encoding="utf-8",
        )
        _git(repo, "add", "rar.py")
        _git(repo, "commit", "-m", "RAR file opener?")

        (repo / "server.py").write_text(
            "def serve():\n    # TODO: cache recent archive in memory\n    return 'updated'\n",
            encoding="utf-8",
        )
        _git(repo, "add", "server.py")
        _git(repo, "commit", "-m", "no idea-- it's been a while")

        commits = mine_repo_commits(repo)
        classification = classify_repo_files(
            repo,
            [
                ".gitignore",
                "comix.conf.example",
                "requirements.txt",
                "template.html",
                "notes.txt",
                "rar.py",
                "server.py",
            ],
            commits,
        )

        assert set(classification.boilerplate) == {
            ".gitignore",
            "comix.conf.example",
            "requirements.txt",
            "template.html",
        }
        assert classification.context_docs == ("notes.txt",)
        assert classification.vendored_code == ("rar.py",)
        assert classification.modules == {"root": ("server.py",)}

        fake_backend = MagicMock()
        fake_backend.synthesize.side_effect = ["## What Summary", "## Why Dossier"]
        fake_backend.last_usage = {
            "num_turns": 1,
            "input_tokens": 100,
            "output_tokens": 50,
        }

        result = run_v2_spike(repo, backend=fake_backend)

        # Exactly 2 LLM calls total: 1 What summary + 1 root module Why dossier
        assert fake_backend.synthesize.call_count == 2
        assert len(result.telemetry) == 2
        assert "return 'updated'" in result.why_prompts["root"]
        assert "no idea-- it's been a while" in result.why_prompts["root"]
        assert "+    return 'updated'" in result.why_prompts["root"]
