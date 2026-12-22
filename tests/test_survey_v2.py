"""End-to-end tests for Phase-3 progressive multi-doc synthesis (`generate_v2_survey`)."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess

from antiquarian.dossiers import generate_v2_survey

_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


class _StubV2Backend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.last_usage = {"num_turns": 1, "input_tokens": 200, "output_tokens": 120}

    def synthesize(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        timeout_seconds: int = 300,
        log=lambda _m: None,
    ) -> str:
        self.calls.append((system_prompt, user_prompt))
        if "ANTIQUARIAN_MYSTERIES" in system_prompt:
            return (
                "## Role & Drift from Original Intent\n"
                "Pivoted from a JSON pitch to an HTML Twisted server.\n\n"
                "## Chesterton's Fences\n"
                "### [F1] Script import guard (`server.py:4`, `deadbeef`)\n"
                "Allows `tests.py` to import `server` without starting the reactor.\n\n"
                "## Graveyard (Tried & Abandoned)\n"
                "### [G1] Direct `rarfile` extraction\n"
                "Dropped after missing `unrar` binary failures.\n\n"
                "<!-- ANTIQUARIAN_MYSTERIES -->\n"
                "### [M1] Why did `no idea` change the return string (`server.py:3`)?\n"
                "**Evidence:** Diff swapped `'html'` to `'updated'`.\n"
                "**Hypotheses:** (a) Stale working-tree edit after hiatus, or (b) smoke test.\n"
            )
        return (
            "## Pitch vs. HEAD Reality\n"
            "Small comic server prototype in Python.\n\n"
            "## Movements / Acts\n"
            "- **Act 1:** Initial build and archive experiments.\n\n"
            "## Dramatis Personae\n"
            "- **Tom Clancy** — Sole committer; Stephan Sokolow authored vendored `rar.py`.\n"
        )


def _seed_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "comix_mini"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Tom Clancy")
    _git(repo, "config", "user.email", "tclancy@example.com")

    (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    (repo / "comix.conf.example").write_text("[basics]\nport=8080\n", encoding="utf-8")
    (repo / "requirements.txt").write_text("Twisted>=11.1\n", encoding="utf-8")
    (repo / "template.html").write_text("<html>%(body)s</html>\n", encoding="utf-8")
    (repo / "notes.txt").write_text("Concept: JSON API\n", encoding="utf-8")
    (repo / "server.py").write_text(
        "def serve():\n    # TODO: bound cache size\n    return 'html'\n"
        "if __name__ == '__main__':\n    serve()\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial scaffold")

    (repo / "rar.py").write_text(
        '__author__ = "Stephan Sokolow"\nclass RarFile:\n    pass\n',
        encoding="utf-8",
    )
    _git(repo, "add", "rar.py")
    _git(repo, "commit", "-m", "RAR file opener?")

    (repo / "server.py").write_text(
        "def serve():\n    # TODO: bound cache size\n    return 'updated'\n"
        "if __name__ == '__main__':\n    serve()\n",
        encoding="utf-8",
    )
    _git(repo, "add", "server.py")
    _git(repo, "commit", "-m", "no idea-- it's been a while")
    return repo


class TestGenerateV2Survey:
    def test_writes_linked_doc_tree_caches_digests_and_ingests_oral_answers(
        self, tmp_path: Path
    ) -> None:
        repo = _seed_sample_repo(tmp_path)
        backend = _StubV2Backend()

        res = generate_v2_survey(repo, backend=backend, fetch_prs=False)

        # Exactly 1 module call + 1 index call = 2 total (0 on boilerplate/vendor/notes)
        assert len(backend.calls) == 2
        assert res.index_path.is_file()
        assert res.mysteries_path.is_file()
        assert res.module_paths["root"].is_file()

        # Verify every relative Markdown link across all generated docs resolves on disk
        docs_to_check = [
            res.index_path,
            res.mysteries_path,
            *res.module_paths.values(),
        ]
        resolved_targets: list[Path] = []
        for doc_path in docs_to_check:
            content = doc_path.read_text(encoding="utf-8")
            for raw_target in _MD_LINK_RE.findall(content):
                if "://" in raw_target or raw_target.startswith("#"):
                    continue
                rel_file = raw_target.split("#", 1)[0]
                target_path = (doc_path.parent / rel_file).resolve()
                assert target_path.is_file(), (
                    f"Broken link {raw_target!r} in {doc_path}"
                )
                resolved_targets.append(target_path)

        # Reachability control: ensure we actually checked real cross-document links
        assert len(resolved_targets) >= 4

        # Second run with unchanged repo hits digest cache: 0 additional LLM calls
        generate_v2_survey(repo, backend=backend, fetch_prs=False)
        assert len(backend.calls) == 2

        # Adding .antiquarian/answers.md invalidates module digest (index prose stays cached!)
        (repo / ".antiquarian" / "answers.md").write_text(
            "## M1\nCommitted leftover smoke-test edit after 8-month break.\n",
            encoding="utf-8",
        )
        generate_v2_survey(repo, backend=backend, fetch_prs=False)
        assert len(backend.calls) == 3
        module_user_prompt = backend.calls[2][1]
        assert "Committed leftover smoke-test edit" in module_user_prompt
