"""TDD unit and Hypothesis property tests for v2.1 adaptive module partitioning and prompt scaling."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess

from hypothesis import given
from hypothesis import strategies as st
import pytest

from antiquarian.dossiers import (
    _build_index_user_prompt,
    _build_module_user_prompt,
    generate_v2_survey,
)
from antiquarian.mining import mine_repo_history
from antiquarian.models import FileTouch, MinedCommit
from antiquarian.pipeline import render_broadsheet_site
from antiquarian.triage import (
    classify_repo_files,
    partition_package_files,
    redact_sensitive_literals,
    select_inflection_diffs,
)
from antiquarian.why import generate_why_dossier


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


class _StubBackend:
    name = "stub-scale"

    def preflight(self) -> None:
        return None

    def synthesize(self, system_prompt: str, user_prompt: str, *, log=None) -> str:
        if "Repo Summary" in system_prompt:
            return (
                "## Pitch vs. HEAD Reality\n"
                "Async and sync HTTP client.\n\n"
                "## Movements / Acts\n"
                "- Act 1: Initial build.\n\n"
                "## Dramatis Personae\n"
                "- Core Maintainer: Built transport and client layers.\n"
            )
        return (
            "## Role & Drift from Original Intent\n"
            "Handles HTTP lifecycle.\n\n"
            "## Chesterton's Fences\n"
            "### [F1] Connection pool lock (`httpx/_client.py:10`, `deadbeef`)\n"
            "Prevents reentry race.\n\n"
            "## Broken Seams & Graveyard\n"
            "### [G1] Direct urllib3 adapter (`httpx/_client.py:20`, `deadbeef`)\n"
            "Replaced by httpcore.\n\n"
            "## Couplings & Aged Admissions\n"
            "- Coupled with transport tests.\n\n"
            "<!-- ANTIQUARIAN_MYSTERIES -->\n"
            "### [M1] Why keep fallback timeout sentinel?\n"
            "**Evidence:** `httpx/_client.py:12`.\n"
            "**Hypotheses:** Backwards compatibility with 0.x.\n"
        )


class TestNonRuntimeAndTestTriage:
    def test_non_runtime_plumbing_and_tests_do_not_spawn_junk_modules(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Maintainer")
        _git(repo, "config", "user.email", "maint@example.com")

        (repo / ".github" / "workflows").mkdir(parents=True)
        (repo / ".github" / "ISSUE_TEMPLATE").mkdir(parents=True)
        (repo / ".github" / "CONTRIBUTING.md").write_text(
            "# Contributing\nRun pytest.\n", encoding="utf-8"
        )
        (repo / ".github" / "PULL_REQUEST_TEMPLATE.md").write_text(
            "## Summary\n", encoding="utf-8"
        )
        (repo / ".github" / "ISSUE_TEMPLATE" / "1-issue.md").write_text(
            "Bug report\n", encoding="utf-8"
        )
        (repo / ".github" / "dependabot.yml").write_text(
            "version: 2\n", encoding="utf-8"
        )
        (repo / ".github" / "workflows" / "ci.yml").write_text(
            "name: ci\n", encoding="utf-8"
        )

        (repo / "pyproject.toml").write_text(
            "[project]\nname='pkg'\n", encoding="utf-8"
        )
        (repo / "mkdocs.yml").write_text("site_name: pkg\n", encoding="utf-8")

        (repo / "scripts").mkdir()
        for s in ("lint", "test", "build", "clean"):
            (repo / "scripts" / s).write_text("#!/bin/sh\npytest\n", encoding="utf-8")

        (repo / "pkg").mkdir()
        (repo / "pkg" / "core.py").write_text(
            "def send(url: str) -> int:\n    return 200\n", encoding="utf-8"
        )

        (repo / "tests" / "client").mkdir(parents=True)
        (repo / "tests" / "test_core.py").write_text(
            "def test_send():\n    assert True\n", encoding="utf-8"
        )
        (repo / "tests" / "client" / "test_redirects.py").write_text(
            "def test_redirect():\n    assert True\n", encoding="utf-8"
        )

        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "initial skeleton")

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
        cls = classify_repo_files(repo, tracked, commits)

        assert ".github/CONTRIBUTING.md" in cls.context_docs
        assert {
            ".github/PULL_REQUEST_TEMPLATE.md",
            ".github/ISSUE_TEMPLATE/1-issue.md",
            ".github/dependabot.yml",
            ".github/workflows/ci.yml",
            "pyproject.toml",
            "mkdocs.yml",
            "scripts/lint",
            "scripts/test",
            "scripts/build",
            "scripts/clean",
        } <= set(cls.boilerplate)
        assert set(cls.test_files) == {
            "tests/test_core.py",
            "tests/client/test_redirects.py",
        }
        assert list(cls.modules.keys()) == ["pkg"]

    def test_substantial_scripts_directory_stays_an_active_module(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Maintainer")
        _git(repo, "config", "user.email", "maint@example.com")

        (repo / "pkg").mkdir()
        (repo / "pkg" / "app.py").write_text(
            "def run():\n    return 1\n", encoding="utf-8"
        )
        (repo / "scripts").mkdir()
        big_script = "\n".join(f"def step_{i}():\n    return {i}" for i in range(45))
        (repo / "scripts" / "migrate_ledger.py").write_text(
            big_script + "\n", encoding="utf-8"
        )

        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init with real migration script")

        tracked = ["pkg/app.py", "scripts/migrate_ledger.py"]
        commits = mine_repo_history(repo)
        cls = classify_repo_files(repo, tracked, commits)
        assert "scripts" in cls.modules
        assert cls.modules["scripts"] == ("scripts/migrate_ledger.py",)


class TestAdaptiveModulePartitioning:
    def test_oversized_single_package_splits_subpackages_and_clusters_flat_siblings(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Maintainer")
        _git(repo, "config", "user.email", "maint@example.com")

        (repo / "httpx" / "_transports").mkdir(parents=True)
        for tname in ("base.py", "default.py", "asgi.py"):
            (repo / "httpx" / "_transports" / tname).write_text(
                "\n".join(f"def transport_{i}(): return {i}" for i in range(40)) + "\n",
                encoding="utf-8",
            )

        # 9 flat sibling files with clear domain import clusters
        files_src = {
            "httpx/__init__.py": "from ._api import request\nfrom ._client import Client\n",
            "httpx/_api.py": "from ._client import Client\n" + "x = 1\n" * 120,
            "httpx/_client.py": "from ._config import Timeout\n" + "y = 2\n" * 450,
            "httpx/_config.py": "class Timeout: pass\n" + "z = 3\n" * 110,
            "httpx/_urls.py": "from ._urlparse import urlparse\n" + "u = 4\n" * 350,
            "httpx/_urlparse.py": "def urlparse(raw): return raw\n" + "p = 5\n" * 340,
            "httpx/_models.py": "from ._content import encode\nfrom ._decoders import GZip\n"
            + "m = 6\n" * 420,
            "httpx/_content.py": "def encode(b): return b\n" + "c = 7\n" * 150,
            "httpx/_decoders.py": "class GZip: pass\n" + "d = 8\n" * 160,
        }
        for rel, body in files_src.items():
            (repo / rel).write_text(body, encoding="utf-8")

        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "initial httpx package")

        # Reinforce urls <-> urlparse co-change
        (repo / "httpx/_urls.py").write_text(
            files_src["httpx/_urls.py"] + "# rev1\n", encoding="utf-8"
        )
        (repo / "httpx/_urlparse.py").write_text(
            files_src["httpx/_urlparse.py"] + "# rev1\n", encoding="utf-8"
        )
        _git(repo, "add", "httpx/_urls.py", "httpx/_urlparse.py")
        _git(repo, "commit", "-m", "tighten url normalization")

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
        cls = classify_repo_files(repo, tracked, commits)

        # Reachability controls before aggregate assertions
        assert len(cls.modules) >= 3
        assert "httpx/_transports" in cls.modules
        assert set(cls.modules["httpx/_transports"]) == {
            "httpx/_transports/asgi.py",
            "httpx/_transports/base.py",
            "httpx/_transports/default.py",
        }

        all_assigned = [f for group in cls.modules.values() for f in group]
        assert len(all_assigned) == len(tracked)
        assert set(all_assigned) == set(tracked)
        assert all(1 <= len(group) <= 7 for group in cls.modules.values())

        # _urls.py and _urlparse.py must land in the same cluster
        urls_cluster = next(
            files for files in cls.modules.values() if "httpx/_urls.py" in files
        )
        assert "httpx/_urlparse.py" in urls_cluster

    @given(
        stems=st.lists(
            st.from_regex(r"_[a-z]{3,8}", fullmatch=True),
            min_size=1,
            max_size=18,
            unique=True,
        ),
        line_counts=st.lists(
            st.integers(min_value=5, max_value=1500), min_size=18, max_size=18
        ),
    )
    def test_prop_partition_package_files_is_exact_disjoint_partition(
        self, stems: list[str], line_counts: list[int]
    ) -> None:
        sources: dict[str, str] = {}
        for idx, stem in enumerate(stems):
            fp = f"pkg/{stem}.py"
            imp = (
                f"from .{stems[(idx + 1) % len(stems)]} import x\n"
                if len(stems) > 1
                else ""
            )
            body = imp + ("a = 1\n" * min(line_counts[idx], 80))
            sources[fp] = body

        t0 = datetime(2024, 1, 1, tzinfo=timezone.utc)
        commits = [
            MinedCommit(
                id="01TEST",
                sha=f"{i:040x}",
                author="Dev",
                author_email="dev@example.com",
                timestamp=t0 + timedelta(days=i),
                hour_of_day=12,
                day_of_week=1,
                message="touch pair",
                file_touches=tuple(
                    FileTouch(file_path=fp, additions=10, deletions=2)
                    for fp in list(sources.keys())[
                        i % len(sources) : (i % len(sources)) + 2
                    ]
                ),
            )
            for i in range(min(6, len(sources)))
        ]

        part1 = partition_package_files("pkg", sources, commits)
        part2 = partition_package_files("pkg", sources, commits)

        # Reachability control
        assert part1, "partition must produce at least one module"
        assert part1 == part2

        assigned = [f for grp in part1.values() for f in grp]
        assert len(assigned) == len(sources)
        assert set(assigned) == set(sources.keys())
        assert all(len(grp) > 0 for grp in part1.values())


class TestPromptScalingAndMultiModuleRouting:
    def test_large_file_prompt_exposes_tail_ast_outline_and_test_couplings(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Maintainer")
        _git(repo, "config", "user.email", "maint@example.com")

        (repo / "httpx").mkdir()
        client_lines = ["class BaseClient:\n    def close(self):\n        pass\n"]
        client_lines.extend(f"CONST_{i} = {i}\n" for i in range(1250))
        client_lines.append(
            "class TailAsyncClient:\n    async def send_stream(self, req):\n        return req\n"
        )
        (repo / "httpx" / "_client.py").write_text(
            "".join(client_lines), encoding="utf-8"
        )
        for extra in ("_api.py", "_config.py", "_auth.py"):
            (repo / "httpx" / extra).write_text(
                "\n".join(f"def fn_{i}(): return {i}" for i in range(180)) + "\n",
                encoding="utf-8",
            )

        (repo / "tests").mkdir()
        (repo / "tests" / "test_async_client.py").write_text(
            "def test_tail():\n    assert True\n", encoding="utf-8"
        )

        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "initial client and async test")

        for rev in range(3):
            with (repo / "httpx" / "_client.py").open("a", encoding="utf-8") as fh:
                fh.write(f"# rev {rev}\n")
            with (repo / "tests" / "test_async_client.py").open(
                "a", encoding="utf-8"
            ) as fh:
                fh.write(f"# rev {rev}\n")
            _git(repo, "add", "httpx/_client.py", "tests/test_async_client.py")
            _git(repo, "commit", "-m", f"update async stream rev {rev}")

        tracked = [
            "httpx/_client.py",
            "httpx/_api.py",
            "httpx/_config.py",
            "httpx/_auth.py",
            "tests/test_async_client.py",
        ]
        commits = mine_repo_history(repo)
        cls = classify_repo_files(repo, tracked, commits)
        diffs = select_inflection_diffs(repo, cls.modules["httpx"], commits)

        prompt = _build_module_user_prompt(
            repo,
            "httpx",
            cls.modules["httpx"],
            cls,
            commits,
            (),
            diffs,
            {},
            (),
        )
        assert "TailAsyncClient" in prompt
        assert "send_stream" in prompt
        assert "tests/test_async_client.py" in prompt
        assert len(prompt) < 120_000

    def test_index_prompt_caps_many_contributors_with_long_tail_summary(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Lead")
        _git(repo, "config", "user.email", "lead@example.com")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")

        t0 = datetime(2023, 1, 1, tzinfo=timezone.utc)
        commits = [
            MinedCommit(
                id=f"01C{i:03d}",
                sha=f"{i + 1:040x}",
                author=f"Contributor {i % 25}",
                author_email=f"c{i % 25}@example.com",
                timestamp=t0 + timedelta(days=i),
                hour_of_day=10,
                day_of_week=2,
                message=f"change {i}",
                file_touches=(FileTouch("app.py", 3, 1),),
            )
            for i in range(40)
        ]
        cls = classify_repo_files(repo, ["app.py"], commits[:1])
        idx_prompt = _build_index_user_prompt(
            repo, cls, commits, {"root": "App summary."}
        )
        contrib_section = idx_prompt.split("## Contributors", 1)[1].split("## ", 1)[0]
        bullet_lines = [
            ln for ln in contrib_section.splitlines() if ln.startswith("- ")
        ]
        assert len(bullet_lines) <= 9
        assert "long-tail contributor" in contrib_section

    def test_why_and_render_v2_resolve_adaptive_parent_module(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTIQUARIAN_CACHE_ARCHIVE", str(tmp_path / "archive"))
        repo = tmp_path / "httpx-mini"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Maintainer")
        _git(repo, "config", "user.email", "maint@example.com")

        (repo / "httpx" / "_transports").mkdir(parents=True)
        for t in ("base.py", "default.py"):
            (repo / "httpx" / "_transports" / t).write_text(
                "\n".join(f"def tr_{i}(): return {i}" for i in range(50)) + "\n",
                encoding="utf-8",
            )
        for idx in range(8):
            name = "_client.py" if idx == 0 else f"_mod{idx}.py"
            (repo / "httpx" / name).write_text(
                "def send_request():\n    return 200\n" + ("v = 1\n" * 60),
                encoding="utf-8",
            )

        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "initial multi-cluster package")

        stub = _StubBackend()
        survey_res = generate_v2_survey(repo, fetch_prs=False, backend=stub)
        assert len(survey_res.module_paths) >= 2

        parent_mod_name, parent_mod_path = next(
            (m, p)
            for m, p in survey_res.module_paths.items()
            if "`httpx/_client.py`" in p.read_text(encoding="utf-8")
        )
        assert parent_mod_name != "httpx"

        why_res = generate_why_dossier(
            repo, "httpx/_client.py:send_request", fetch_prs=False, backend=stub
        )
        expected_slug = parent_mod_path.stem
        assert f"[Parent Module](../modules/{expected_slug}.md)" in why_res.markdown
        assert (
            "../files/httpx___client.py__send_request.md"
            in parent_mod_path.read_text(encoding="utf-8")
        )

        out_html = render_broadsheet_site(
            repo, repo / ".antiquarian" / "render" / "index.html"
        )
        index_html = out_html.read_text(encoding="utf-8")
        assert "httpx/_transports" in index_html
        assert parent_mod_name in index_html

        why_html = (
            repo
            / ".antiquarian"
            / "render"
            / "files"
            / "httpx___client.py__send_request.html"
        ).read_text(encoding="utf-8")
        assert f'href="../modules/{expected_slug}.html"' in why_html


class TestLegacyWebRepoTriageAndRedaction:
    def test_legacy_django_svn_artifacts_triaged_out_of_active_modules(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "ge_mini"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Tom Clancy")
        _git(repo, "config", "user.email", "tclancy@example.com")

        (repo / ".idea").mkdir()
        (repo / ".idea" / "misc.xml").write_text("<project/>\n", encoding="utf-8")

        (repo / "sphinx" / "_build" / "html").mkdir(parents=True)
        (repo / "sphinx" / "conf.py").write_text("project = 'ge'\n", encoding="utf-8")
        (repo / "sphinx" / "_build" / "html" / "index.html").write_text(
            "<html>" + ("line\n" * 120) + "</html>\n", encoding="utf-8"
        )

        (repo / "includes" / "grappelli").mkdir(parents=True)
        (repo / "includes" / "grappelli" / "jquery-1.7.2.min.js").write_text(
            "/*! jQuery v1.7.2 */" + ("a=1;" * 800) + "\n", encoding="utf-8"
        )
        (repo / "includes" / "grappelli" / "plugin.js").write_text(
            "/* Copyright (c) 2011 Patrick Kranzlmueller */\n"
            + ("function init() { return 1; }\n" * 30),
            encoding="utf-8",
        )

        (repo / "measurements" / "migrations").mkdir(parents=True)
        (repo / "measurements" / "migrations" / "0001_initial.py").write_text(
            "class Migration:\n    pass\n", encoding="utf-8"
        )
        (repo / "measurements" / "fixtures").mkdir()
        (repo / "measurements" / "fixtures" / "heat-pumps.json").write_text(
            '[{"pk": 1}]\n' * 100, encoding="utf-8"
        )
        (repo / "measurements" / "live_responses").mkdir()
        (repo / "measurements" / "live_responses" / "Thompson-2012.xml").write_text(
            "<xml/>\n" * 120, encoding="utf-8"
        )
        (repo / "measurements" / "testfiles").mkdir()
        (repo / "measurements" / "testfiles" / "sample.xml").write_text(
            "<sample/>\n", encoding="utf-8"
        )
        (repo / "measurements" / "models.py").write_text(
            "class Install:\n    pass\n", encoding="utf-8"
        )
        (repo / "measurements" / "views.py").write_text(
            "def dashboard():\n    return 200\n", encoding="utf-8"
        )

        (repo / "templates" / "console").mkdir(parents=True)
        (repo / "templates" / "console" / "data.html").write_text(
            "<div>\n" + ("<span>row</span>\n" * 150) + "</div>\n", encoding="utf-8"
        )

        _git(repo, "add", "-f", ".")
        _git(repo, "commit", "-m", "Imported from SVN by Bitbucket")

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
        cls = classify_repo_files(repo, tracked, commits)

        assert {
            "includes/grappelli/jquery-1.7.2.min.js",
            "includes/grappelli/plugin.js",
        } <= set(cls.vendored_code)
        assert "measurements/testfiles/sample.xml" in cls.test_files
        assert {
            ".idea/misc.xml",
            "sphinx/conf.py",
            "sphinx/_build/html/index.html",
            "measurements/migrations/0001_initial.py",
            "measurements/fixtures/heat-pumps.json",
            "measurements/live_responses/Thompson-2012.xml",
            "templates/console/data.html",
        } <= set(cls.boilerplate)
        assert cls.modules == {
            "measurements": ("measurements/models.py", "measurements/views.py")
        }

    def test_redact_sensitive_literals_masks_secrets_in_prompts_and_diffs(
        self, tmp_path: Path
    ) -> None:
        raw = (
            'TIME_ZONE = "America/New_York"\n'
            'SECRET_KEY = "raw-django-secret-value-999"\n'
            "AWS_KEY = 'AKIAFAKEKEY987654321'\n"
            'EMAIL_HOST_PASSWORD = "smtp-plain-password"\n'
        )
        redacted = redact_sensitive_literals(raw)
        assert "America/New_York" in redacted
        assert "SECRET_KEY" in redacted
        assert "AWS_KEY" in redacted
        assert "EMAIL_HOST_PASSWORD" in redacted
        assert "raw-django-secret-value-999" not in redacted
        assert "AKIAFAKEKEY987654321" not in redacted
        assert "smtp-plain-password" not in redacted
        assert "[REDACTED_BY_ANTIQUARIAN]" in redacted

        repo = tmp_path / "sec_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Dev")
        _git(repo, "config", "user.email", "dev@example.com")
        (repo / "settings.py").write_text(raw, encoding="utf-8")
        _git(repo, "add", "settings.py")
        _git(repo, "commit", "-m", "initial settings")

        commits = mine_repo_history(repo)
        cls = classify_repo_files(repo, ["settings.py"], commits)
        diffs = select_inflection_diffs(repo, ("settings.py",), commits)
        mod_prompt = _build_module_user_prompt(
            repo, "root", ("settings.py",), cls, commits, (), diffs, {}, ()
        )
        assert "raw-django-secret-value-999" not in mod_prompt
        assert "AKIAFAKEKEY987654321" not in mod_prompt
        assert "smtp-plain-password" not in mod_prompt
        assert "[REDACTED_BY_ANTIQUARIAN]" in mod_prompt
