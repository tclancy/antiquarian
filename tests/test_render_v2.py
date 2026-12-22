"""Tests for Phase-5 derived v2 visual broadsheet and drill-down HTML card rendering."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess

from hypothesis import given
from hypothesis import strategies as st
import pytest

from antiquarian.dossiers import generate_v2_survey
from antiquarian.pipeline import render_broadsheet_site
from antiquarian.render_data import extract_render_data
from antiquarian.render_v2 import parse_v2_module_doc, parse_v2_mysteries_doc
from antiquarian.why import generate_why_dossier

_HREF_RE = re.compile(r'href="([^"]+)"')


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


class _StubPhase5Backend:
    def __init__(self) -> None:
        self.last_usage = {"num_turns": 1, "input_tokens": 100, "output_tokens": 80}

    def synthesize(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        timeout_seconds: int = 300,
        log=lambda _m: None,
    ) -> str:
        if "ANTIQUARIAN_MYSTERIES" in system_prompt:
            return (
                "## Role & Drift from Original Intent\n"
                "Pivoted from a JSON API pitch to a Twisted HTML comic server.\n\n"
                "## Chesterton's Fences\n"
                "### [F1] Import-Safe `__main__` Guard (`server.py:5`, `deadbeef`)\n"
                "Keeps `unittest` imports from starting the reactor.\n\n"
                "## Broken Seams & Graveyard\n"
                "### [R1] CBZ Return Overwrite (`server.py:4`, `cafebabe`)\n"
                "Discards extracted `paths` in favor of a hardcoded error list.\n\n"
                "### [G1] Retired `rarfile` Dependency (`server.py:1`, `feedface`)\n"
                "Replaced after external `unrar` binary failures.\n\n"
                "## Couplings & Aged Admissions\n"
                "- Co-changes tightly with `notes.txt` and `comix.conf`.\n\n"
                "<!-- ANTIQUARIAN_MYSTERIES -->\n"
                "### [M1] Why did cleanup overwrite `return paths` (`server.py:4`, `cafebabe`)?\n"
                "**Evidence:** Working return line in prior commit replaced during cleanup.\n"
                "**Hypotheses:** Leftover manual error-template test or copy-paste slip.\n"
            )
        if "On-Demand HEAD-Backward Deep Dive" in system_prompt:
            return (
                "## Purpose & Current Behavior\n"
                "Unpacks `.cbz` archive pages into temporary storage.\n\n"
                "## Chesterton's Fences, Regressions & Graveyard\n"
                "### [R1] Overwritten Return List (`server.py:4`, `cafebabe`)\n"
                "Populates `paths` and returns error sentinel.\n"
            )
        return (
            "## Pitch vs. HEAD Reality\n"
            "Twisted comic server built in Python 2 across two bursts.\n\n"
            "## Movements / Acts\n"
            "- **Act 1:** Core Twisted server and archive readers.\n\n"
            "## Dramatis Personae\n"
            "- **Tom Clancy:** Sole committer across server and tests.\n"
        )


class TestV2MarkdownCardParsers:
    def test_parses_structured_fences_regressions_graveyard_and_mysteries(self) -> None:
        mod_md = (
            "[← Repo Summary](../index.md) · [Unsolved Mysteries](../mysteries.md)\n\n"
            "# Module `root` — Why Field Guide\n\n"
            "## Role & Drift from Original Intent\n"
            "HTML server instead of JSON.\n\n"
            "## Chesterton's Fences\n"
            "### [F1] Main Guard (`server.py:398`, `5127543e`)\n"
            "Prevents import hang.\n\n"
            "## Broken Seams & Graveyard\n"
            "### [R1] Broken CBZ Return (`server.py:379`, `41d919b8`)\n"
            "Returns sentinel list.\n\n"
            "### [G1] Dropped `rarfile` (`6317e7fd`)\n"
            "Swapped to pure-Python header parser.\n\n"
            "## Couplings & Aged Admissions\n"
            "- Coupled to `notes.txt`.\n"
        )
        parsed = parse_v2_module_doc("root", mod_md)
        assert "HTML server" in parsed["role"]
        assert len(parsed["cards"]) == 3
        assert [c["kind"] for c in parsed["cards"]] == ["F", "R", "G"]
        assert parsed["cards"][0]["code"] == "F1"
        assert parsed["cards"][1]["code"] == "R1"
        assert parsed["cards"][2]["code"] == "G1"

        myst_md = (
            "[← Repo Summary](index.md)\n\n"
            "# Unsolved Mysteries — `demo`\n\n"
            "### [M1] Why overwrite `return paths`?\n"
            "*Module:* [`root`](modules/root.md)\n\n"
            "**Evidence:** Diff at line 379.\n"
            "**Hypotheses:** Manual test leftover.\n"
        )
        mysteries = parse_v2_mysteries_doc(myst_md)
        assert len(mysteries) == 1
        assert mysteries[0]["code"] == "M1"
        assert mysteries[0]["module"] == "root"
        assert "Diff at line 379" in mysteries[0]["evidence"]
        assert "Manual test leftover" in mysteries[0]["hypotheses"]

    @given(raw=st.text(max_size=800))
    def test_prop_v2_parsers_never_crash(self, raw: str) -> None:
        mod = parse_v2_module_doc("fuzz", raw)
        myst = parse_v2_mysteries_doc(raw)
        assert isinstance(mod, dict)
        assert isinstance(myst, list)


class TestRenderBroadsheetV2EndToEnd:
    def test_renders_v2_broadsheet_module_cards_mysteries_and_on_demand_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTIQUARIAN_CACHE_ARCHIVE", str(tmp_path / "archive"))
        repo = tmp_path / "comix_v2"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Tom Clancy")
        _git(repo, "config", "user.email", "tclancy@example.com")

        (repo / "notes.txt").write_text("Pitch: JSON endpoints\n", encoding="utf-8")
        (repo / "server.py").write_text(
            "def _open_issue_file(p):\n    paths = [p]\n    return paths\n\n"
            "if __name__ == '__main__':\n    _open_issue_file('a.cbz')\n",
            encoding="utf-8",
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "Initial working server")

        (repo / "server.py").write_text(
            "def _open_issue_file(p):\n    paths = [p]\n    return ['error']\n\n"
            "if __name__ == '__main__':\n    _open_issue_file('a.cbz')\n",
            encoding="utf-8",
        )
        _git(repo, "add", "server.py")
        _git(repo, "commit", "-m", "PEP8 cleanup")

        stub = _StubPhase5Backend()
        generate_v2_survey(repo, backend=stub, fetch_prs=False)
        generate_why_dossier(
            repo, "server.py:_open_issue_file", backend=stub, fetch_prs=False
        )

        # extract_render_data reads normalized v2 commits & file_touches seamlessly
        data = extract_render_data(repo)
        assert len(data["commits"]) == 2
        assert "server.py" in data["files"]

        out_index = repo / ".antiquarian" / "render" / "index.html"
        render_broadsheet_site(repo, out_index)

        out_dir = out_index.parent
        mod_html = out_dir / "modules" / "root.html"
        myst_html = out_dir / "mysteries.html"
        why_html = out_dir / "files" / "server.py___open_issue_file.html"

        assert out_index.is_file()
        assert mod_html.is_file()
        assert myst_html.is_file()
        assert why_html.is_file()

        # Verify no CDN font leaks and structured visual cards appear
        index_text = out_index.read_text(encoding="utf-8")
        mod_text = mod_html.read_text(encoding="utf-8")
        myst_text = myst_html.read_text(encoding="utf-8")
        assert "fonts.googleapis.com" not in index_text
        assert "fonts.googleapis.com" not in mod_text
        assert "<svg" in index_text  # Static-complete broadsheet time spine / swimlane
        assert "F1" in mod_text and "R1" in mod_text and "G1" in mod_text
        assert "M1" in index_text and "M1" in myst_text

        # Every relative HTML link across all 4 pages must resolve to an existing file
        html_pages = [out_index, mod_html, myst_html, why_html]
        checked_links: list[Path] = []
        for page in html_pages:
            html = page.read_text(encoding="utf-8")
            for href in _HREF_RE.findall(html):
                if "://" in href or href.startswith(("#", "mailto:")):
                    continue
                rel = href.split("#", 1)[0]
                if not rel:
                    continue
                target = (page.parent / rel).resolve()
                assert target.is_file(), f"Broken href {href!r} in {page}"
                checked_links.append(target)

        # Reachability control
        assert len(checked_links) >= 6
