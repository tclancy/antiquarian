"""Tests for multiline comment & docstring admissions (`antiquarian/admissions.py`)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import subprocess

from antiquarian.admissions import (
    extract_file_admissions,
    parse_admissions_from_text,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


class TestParseAdmissionsFromText:
    def test_narrative_py_system_prompt_produces_zero_false_positives(self) -> None:
        """Regression for v1 bug where SYSTEM_PROMPT string literals charted as 5 FIXMEs."""
        narrative_path = (
            Path(__file__).resolve().parent.parent / "antiquarian" / "narrative.py"
        )
        source = narrative_path.read_text(encoding="utf-8")
        # Positive reachability control on the fixture itself: the raw text DOES mention FIXME/TODO
        assert "TODO/FIXME" in source
        # Parser must ignore non-docstring string literals and comment explanations lacking markers
        parsed = parse_admissions_from_text("antiquarian/narrative.py", source)
        assert not any("ADMISSIONS — when" in text for _, _, text in parsed)

    def test_captures_multiline_docstring_and_contiguous_comments(self) -> None:
        source = '''\
"""Module header."""

PROMPT = """
# TODO: inside a non-docstring string variable — must be ignored!
FIXME: also inside a string variable!
"""

def match_titles(self):
    """Group files by parent folder.

    TODO: The problem with this folder-as-title logic is that it depends
    on walk order under E:\\Comics\\Indies\\Nexus.

    Unrelated second paragraph after blank line.
    """
    # FIXME: normalize Windows separators
    # before stripping root prefix
    sql = "SELECT * FROM todos WHERE kind = 'TODO: not a comment'"
    return sql
'''
        parsed = parse_admissions_from_text("server.py", source)
        # Reachability control before inspecting elements
        assert len(parsed) == 2
        kinds = [k for k, _, _ in parsed]
        texts = [t for _, _, t in parsed]
        assert kinds == ["TODO", "FIXME"]
        assert "E:\\Comics\\Indies\\Nexus." in texts[0]
        assert "Unrelated second paragraph" not in texts[0]
        assert texts[1] == "normalize Windows separators before stripping root prefix"

    def test_handles_python2_syntax_without_crashing_or_warnings(self) -> None:
        py2_source = r'''\
def legacy():
    """Legacy Python 2 function.

    @todo: Migrate print statements and except clauses.
    """
    try:
        print "^\(\d+\)\s*"
    except ValueError, e:
        pass
'''
        parsed = parse_admissions_from_text("legacy_py2.py", py2_source)
        assert len(parsed) == 1
        assert parsed[0][0] == "TODO"
        assert "Migrate print statements" in parsed[0][2]

    def test_non_python_ignores_quoted_todo_strings(self) -> None:
        js_source = """\
const banner = "TODO: do not match inside double quotes";
// TODO: wire abort controller
// across reconnects
"""
        parsed = parse_admissions_from_text("client.js", js_source)
        assert len(parsed) == 1
        assert parsed[0][2] == "wire abort controller across reconnects"


class TestExtractFileAdmissionsWithBlame:
    def test_blames_introducing_commit_and_computes_reproducible_age(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Alice")
        _git(repo, "config", "user.email", "alice@example.com")

        (repo / "app.py").write_text(
            "def run():\n"
            "    # TODO: replace polling with kqueue\n"
            "    # once daemon drops Linux 2.4\n"
            "    return True\n",
            encoding="utf-8",
        )
        _git(repo, "add", "app.py")
        _git(
            repo,
            "commit",
            "-m",
            "initial",
            "--date",
            "2020-01-01T12:00:00+00:00",
        )

        ref_dt = datetime(2020, 1, 31, 12, 0, tzinfo=timezone.utc)
        admissions = extract_file_admissions(repo, "app.py", reference_dt=ref_dt)
        assert len(admissions) == 1
        adm = admissions[0]
        assert adm.kind == "TODO"
        assert adm.line_number == 2
        assert adm.introduced_by == "Alice"
        assert adm.age_days == 30
        assert "once daemon drops Linux 2.4" in adm.text
