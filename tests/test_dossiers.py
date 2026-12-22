"""Unit and property tests for progressive v2 dossiers, mysteries extraction, and oral answers."""

from __future__ import annotations

from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

from antiquarian.dossiers import (
    MysteryEntry,
    OralAnswer,
    assemble_mysteries_markdown,
    count_words,
    load_oral_history_answers,
    module_slug,
    split_module_and_mysteries,
)


class TestModuleSlugAndWordCount:
    def test_module_slug_flattens_slashes(self) -> None:
        assert module_slug("root") == "root"
        assert module_slug("src/alpha") == "src__alpha"

    def test_count_words_counts_whitespace_tokens(self) -> None:
        assert count_words("one two\nthree   four") == 4
        assert count_words("   ") == 0


class TestOralHistoryAnswers:
    def test_returns_empty_tuple_when_file_absent(self, tmp_path: Path) -> None:
        assert load_oral_history_answers(tmp_path) == ()

    def test_parses_markdown_headings_into_oral_answers(self, tmp_path: Path) -> None:
        ans_dir = tmp_path / ".antiquarian"
        ans_dir.mkdir()
        (ans_dir / "answers.md").write_text(
            "# Maintainer Oral History\n\n"
            "## M1: server.py:379 overwrite\n"
            "I hardcoded the error list to test the HTML error view before bed and committed it during PEP8 cleanup.\n\n"
            "## M2: unused subprocess import\n"
            "Started shelling out to unrar CLI, abandoned it when unrar wasn't on Mac.\n",
            encoding="utf-8",
        )
        answers = load_oral_history_answers(tmp_path)
        assert len(answers) == 2
        assert answers[0] == OralAnswer(
            heading="M1: server.py:379 overwrite",
            body="I hardcoded the error list to test the HTML error view before bed and committed it during PEP8 cleanup.",
        )
        assert "unrar CLI" in answers[1].body


class TestSplitModuleAndMysteries:
    def test_splits_delimiter_and_parses_mystery_blocks(self) -> None:
        raw_llm = (
            "## Role & Drift from Original Intent\n"
            "Pivoted from JSON to HTML.\n\n"
            "## Chesterton's Fences\n"
            "### [F1] Reactor shutdown hook (`server.py:102`, `c1b2705f`)\n"
            "Avoids SIGINT collision with Twisted reactor.\n\n"
            "<!-- ANTIQUARIAN_MYSTERIES -->\n"
            "### [M1] Why did `41d919b8` overwrite `return paths` at `server.py:379`?\n"
            "**Evidence:** `acf8afe8` returned `paths`; `41d919b8` replaced it during PEP8 cleanup.\n"
            "**Hypotheses:** (a) Un-reverted manual error-template test, or (b) copy-paste slip.\n\n"
            "### [M2] Why was `import subprocess` added in `acf8afe8` and never called?\n"
            "**Evidence:** Added at `server.py:11` alongside image serving.\n"
            "**Hypotheses:** Aborted attempt to shell out to `unrar`.\n"
        )
        guide_body, mysteries = split_module_and_mysteries("src/core", raw_llm)
        assert "<!-- ANTIQUARIAN_MYSTERIES -->" not in guide_body
        assert "[F1] Reactor shutdown hook" in guide_body
        assert "Why did `41d919b8`" not in guide_body

        assert len(mysteries) == 2
        assert mysteries[0].module_name == "src/core"
        assert "Why did `41d919b8`" in mysteries[0].question
        assert "Un-reverted manual" in mysteries[0].body

    def test_assemble_mysteries_numbers_globally_and_links_modules(self) -> None:
        entries = [
            MysteryEntry(
                module_name="root",
                question="Why did `41d919b8` overwrite `return paths`?",
                body="**Evidence:** `server.py:379`.\n**Hypotheses:** Test leftover.",
            ),
            MysteryEntry(
                module_name="src/auth",
                question="Why is session TTL pinned to 17 minutes?",
                body="**Evidence:** `auth.py:12`.\n**Hypotheses:** Upstream proxy timeout.",
            ),
        ]
        doc = assemble_mysteries_markdown("demo-repo", entries)
        assert "### [M1] Why did `41d919b8` overwrite `return paths`?" in doc
        assert "### [M2] Why is session TTL pinned to 17 minutes?" in doc
        assert "[`root`](modules/root.md)" in doc
        assert "[`src/auth`](modules/src__auth.md)" in doc
        assert "[← Repo Summary](index.md)" in doc

    @given(raw=st.text(max_size=1000))
    def test_prop_split_module_and_mysteries_never_crashes(self, raw: str) -> None:
        body, mysteries = split_module_and_mysteries("root", raw)
        assert isinstance(body, str)
        assert isinstance(mysteries, list)
