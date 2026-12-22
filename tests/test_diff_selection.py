"""Tests for deterministic Top-K inflection & blame-anchored opaque diff selection."""

from __future__ import annotations

from pathlib import Path
import subprocess

from antiquarian.admissions import extract_file_admissions
from antiquarian.mining import mine_repo_history
from antiquarian.triage import select_inflection_diffs


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class TestSelectInflectionDiffs:
    def test_100_commit_module_surfaces_blame_opaque_graveyard_origin_and_todo(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Tom Clancy")
        _git(repo, "config", "user.email", "tclancy@example.com")

        lines = ["def dispatch(req):", "    results = []"]
        (repo / "engine.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
        _git(repo, "add", "engine.py")
        _git(repo, "commit", "-m", "Initial dispatcher engine structure")
        origin_sha = _git(repo, "rev-parse", "HEAD")

        high_delete_sha = ""
        opaque_sha = ""
        todo_sha = ""

        for step in range(2, 101):
            if step == 35:
                # Introduce a 25-line experimental subsystem
                exp = [f"    exp_step_{j} = {j}" for j in range(25)]
                cur = (repo / "engine.py").read_text(encoding="utf-8").splitlines()
                (repo / "engine.py").write_text(
                    "\n".join(cur + exp) + "\n", encoding="utf-8"
                )
                _git(repo, "add", "engine.py")
                _git(
                    repo,
                    "commit",
                    "-m",
                    "feat: add experimental gardener pointer verifier subsystem",
                )
            elif step == 36:
                # Rip out the 25-line subsystem (Graveyard high-delete signal)
                cur = (repo / "engine.py").read_text(encoding="utf-8").splitlines()
                kept = [ln for ln in cur if not ln.startswith("    exp_step_")]
                (repo / "engine.py").write_text(
                    "\n".join(kept) + "\n", encoding="utf-8"
                )
                _git(repo, "add", "engine.py")
                _git(
                    repo,
                    "commit",
                    "-m",
                    "refactor: remove experimental gardener verifier subsystem",
                )
                high_delete_sha = _git(repo, "rev-parse", "HEAD")
            elif step == 62:
                # Opaque commit message whose added guard survives to HEAD via git blame
                cur = (repo / "engine.py").read_text(encoding="utf-8").splitlines()
                cur.append("    if req == 'favicon.ico': return None")
                (repo / "engine.py").write_text("\n".join(cur) + "\n", encoding="utf-8")
                _git(repo, "add", "engine.py")
                _git(repo, "commit", "-m", "no idea-- it's been a while")
                opaque_sha = _git(repo, "rev-parse", "HEAD")
            elif step == 80:
                # Commit planting a surviving TODO admission
                cur = (repo / "engine.py").read_text(encoding="utf-8").splitlines()
                cur.append("    # TODO: bound in-memory archive cache to two issues")
                (repo / "engine.py").write_text("\n".join(cur) + "\n", encoding="utf-8")
                _git(repo, "add", "engine.py")
                _git(
                    repo,
                    "commit",
                    "-m",
                    "docs: record bounded archive cache requirement in engine",
                )
                todo_sha = _git(repo, "rev-parse", "HEAD")
            else:
                # Routine descriptive 1-line increments (>35 chars, non-opaque, tiny churn)
                cur = (repo / "engine.py").read_text(encoding="utf-8").splitlines()
                cur.append(f"    results.append('metric_checkpoint_{step}')")
                (repo / "engine.py").write_text("\n".join(cur) + "\n", encoding="utf-8")
                _git(repo, "add", "engine.py")
                _git(
                    repo,
                    "commit",
                    "-m",
                    f"feat(metrics): record routine telemetry checkpoint step {step} in engine",
                )

        latest_sha = _git(repo, "rev-parse", "HEAD")
        commits = mine_repo_history(repo)
        assert len(commits) == 100
        admissions = extract_file_admissions(repo, "engine.py")
        assert len(admissions) == 1

        selected = select_inflection_diffs(
            repo,
            ("engine.py",),
            commits,
            admissions=admissions,
            top_k=10,
        )

        # Bounded strictly to top_k
        assert len(selected) == 10
        selected_shas = [s.sha for s in selected]

        # Chronological order preserved among selected commits
        sha_index = {c.sha: idx for idx, c in enumerate(commits)}
        assert selected_shas == sorted(selected_shas, key=lambda s: sha_index[s])

        # Origin, latest HEAD commit, and all high-Why anchors surfaced deterministically
        assert origin_sha in selected_shas
        assert latest_sha in selected_shas
        assert high_delete_sha in selected_shas
        assert opaque_sha in selected_shas
        assert todo_sha in selected_shas

        by_sha = {s.sha: s for s in selected}
        assert "blame-opaque" in by_sha[opaque_sha].reasons
        assert "favicon.ico" in by_sha[opaque_sha].file_patches["engine.py"]
        assert "high-delete" in by_sha[high_delete_sha].reasons
        assert "admission-anchor" in by_sha[todo_sha].reasons
