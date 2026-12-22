# Antiquarian v2 — Master Implementation Plan (Phases 1–5)

**Goal:** Evolve Antiquarian from v1's $O(\text{all files})$ chronological biography pipeline into v2's bounded, Google-AI-default, progressive **"What (`index.md`) → Why (`modules/*.md`, `mysteries.md`, on-demand `why`)"** historian, keeping the visual broadsheet intact for re-derivation in Phase 5.

**Spec:** `docs/superpowers/specs/2026-12-22-antiquarian-v2-design.md`

**Global Constraints:**
- Python 3.13+, `uv` only, TDD (`pytest` + Hypothesis where stateful/algebraic), `ruff check` + `ruff format` pre-commit clean.
- Small, single-purpose composable functions (~30 lines max; split when a docstring needs "and").
- Keep `render.py` and `render_data.py` passing existing tests throughout Phases 1–4; Phase 5 re-derives the visual hook after a dedicated design check-in with Tom.
- Branch prefix: `claude/` until `metaframework` migrates to `agent/`.

---

## Phase 1: Foundation — Google AI Default, Normalized Cache v2, Single-Pass Mining & Clean Admissions

**Files:**
- Modify: `antiquarian/backends.py` — flip `DEFAULT_BACKEND_NAME` to `"google-ai"`; add `--tools ""` to `ClaudePBackend` so legacy runs cannot spin up hidden multi-turn `Read` loops.
- Modify: `antiquarian/cache.py` — add v2 normalized tables (`commits`, `file_touches`, `prs_issues`, `dossiers`) and read/write helpers while preserving v1 `commit_features` compatibility until Phase 5.
- Create: `antiquarian/admissions.py` — promote and unit-test AST/tokenizer multiline comment & docstring admission extraction (`TODO`/`FIXME`/`HACK`/`XXX`/`ASSUMPTION`), excluding non-docstring string literals.
- Modify: `antiquarian/mining.py` — add `mine_repo_history(repo_path)` single-pass `git log --reverse --numstat` extractor populating `commits` and per-file `file_touches`.
- Tests: `tests/test_backends.py`, `tests/test_cache_v2.py`, `tests/test_admissions.py`, `tests/test_repo_mining.py`.

**Phase 1 Exit Checks:**
- [x] `resolve_backend_name(None) == "google-ai"` and `DEFAULT_BACKEND` resolves cleanly.
- [x] `ClaudePBackend` passes `--tools ""` in subprocess args.
- [x] `mine_repo_history` mines a multi-file refactor commit once in `commits` and records distinct per-file `additions`/`deletions` in `file_touches`.
- [x] `extract_admissions` captures full multiline docstring `TODO`s on Python 2 & 3 sources and returns `0` matches on `SYSTEM_PROMPT` string literals in `antiquarian/narrative.py`.
- [x] `uv run pytest` and `uv run pre-commit run --all-files` green.

---

## Phase 2: Stage-0 Triage, Blame-Anchored Top-K Diff Selector & Batched GitHub PR+Issue Enrichment

**Files:**
- Create: `antiquarian/triage.py` — pure functions for `classify_repo_files` (`boilerplate`, `context_docs`, `vendored_code`, `modules`), `compute_word_budget(loc, commit_count)`, and `select_inflection_diffs(repo_path, module_files, commits, admissions, top_k=20)` (blame-anchored opaque commits + reverts/high-deletes + `z > 1.5` outliers + issue/admission commits).
- Modify: `antiquarian/prs.py` — add `fetch_prs_and_issues_batch(owner, repo, shas)` using `gh api graphql` in chunks of 50 commits to fetch PR number, title, body, and `closingIssuesReferences { number title body }` in 1–3 calls per repo (graceful fallback when offline or non-GitHub).
- Tests: `tests/test_triage.py`, `tests/test_diff_selection.py`, `tests/test_prs_graphql.py`.

**Phase 2 Exit Checks:**
- [x] `classify_repo_files` classifies `py.typed`, `CNAME`, `LICENSE`, `.gitignore`, `.pbxproj`, empty `__init__.py`, and `requirements.txt` as `boilerplate` (`0` LLM calls), and detects vendored files by `__author__` mismatch or single bulk-drop heuristic.
- [x] On a synthetic 100-commit module history containing an opaque `"no idea"` commit that still owns live `HEAD` lines via `git blame`, `select_inflection_diffs(..., top_k=10)` deterministically includes that commit's unified diff while keeping all 100 commits in the 1-line summary ledger.
- [x] `fetch_prs_and_issues_batch` parses batched GraphQL responses into `prs_issues` cache rows including linked Issue titles/bodies.

---

## Phase 3: Progressive Multi-Doc Synthesis (`index.md`, `modules/*.md`, `mysteries.md`, `answers.md`)

**Files:**
- Create: `antiquarian/dossiers.py` — prompt builders and structured output validators for:
  - `synthesize_repo_index` → `<repo>/.antiquarian/index.md` (`200–450` words, relative links to `modules/<slug>.md` and `mysteries.md`).
  - `synthesize_module_dossier` → `<repo>/.antiquarian/modules/<slug>.md` (proportional word ceiling `250–450` / `450–750` / `750–1,100`, `[F1]`/`[R1]`/`[G1]` headings, strict "Archaeology, Not Static Linting" prompt rule, `.antiquarian/answers.md` oral-history injection, plus inline `[M*]` mystery blocks extracted into `mysteries.md` so no extra LLM call is wasted).
  - `assemble_mysteries_doc` → `<repo>/.antiquarian/mysteries.md` (aggregates and numbers `[M1..Mn]` across modules, cross-linking back to `modules/<slug>.md`).
- Modify: `antiquarian/pipeline.py` & `antiquarian/cli.py` — wire `antiquarian survey` to run the Stage 0 → Stage 1 → Stage 2 pipeline with digest caching in `dossiers`; delete `antiquarian/spike_v2.py` once superseded.
- Tests: `tests/test_dossiers.py`, `tests/test_survey_v2.py`.

**Phase 3 Exit Checks:**
- [x] Running `uv run antiquarian survey --repo ../Comix-CBR-Server` makes exactly `2` single-turn Google AI calls, writes `index.md`, `modules/root.md`, and `mysteries.md`, and every relative Markdown link resolves on disk.
- [x] Word-count verification on `Comix-CBR-Server`: `index.md <= 450` words (`298w`), `modules/root.md <= 500` words (`476w`), zero unused-import/PEP8 lint padding, and `mysteries.md` captures the concrete unanswered anomalies (`41d919b8` CBZ return overwrite, uncalled `subprocess`/`defer`, etc.).
- [x] Adding a sample answer to `.antiquarian/answers.md` for `M1` causes re-run to incorporate the explanation into `modules/root.md` and drop `M1` from open `mysteries.md`.
- [x] Scale verification: `generate_v2_survey` executes strictly `1 + len(modules)` calls (zero per-file essay fan-out).

---

## Phase 4: On-Demand Deep Dive (`antiquarian why <path[:symbol]>`)

**Files:**
- Create: `antiquarian/why.py` — resolves `<file>` or `<file>:<symbol>` (locating function/class line span at `HEAD` via `ast` / regex), runs `git log -L <start>,<end>:<file>` (for symbols) or `git log --follow` + top-K diff selection (for files), pulls parent module context if cached, synthesizes `<repo>/.antiquarian/files/<safe_name>.md` in `1` call, and updates a `## On-Demand File Dossiers` link list at the foot of the parent `modules/<slug>.md`.
- Modify: `antiquarian/cli.py` — add `antiquarian why <target>` CLI command.
- Tests: `tests/test_why_command.py`.

**Phase 4 Exit Checks:**
- [x] `uv run antiquarian why server.py:_open_issue_file --repo ../Comix-CBR-Server` runs `git log -L` over `_open_issue_file`, executes `1` LLM call, writes `.antiquarian/files/server.py___open_issue_file.md` (`<= 400` words), and reuses the cached dossier on a second invocation when `HEAD` hasn't moved.

---

## Phase 5: Re-Derived Visual Broadsheet Hook (`render` v2 — Follow-On After Design Check-In)

**Gate:** Stop and hold a focused visual-derivation design pass with Tom before writing Phase 5 code, inspecting real Phase-3 outputs from `Comix-CBR-Server` and `httpx` side by side.

**Scope of Phase 5:**
- Derive the visual landing broadsheet (`render/index.html`) directly from `cache.db` v2 deterministic signals (`Acts`, contributor swimlane, module coupling/health cards, Mystery teaser strip) + `index.md`.
- Render human-scannable HTML module & mystery pages from `modules/*.md` and `mysteries.md` using the structured `[F*]` (Fence), `[R*]` (Regression), `[G*]` (Graveyard), and `[M*]` (Mystery) blocks — retiring `render_data.py`'s fragile v1 `**Arc N — ...**` prose regex scraper once the v2 visual surface replaces it.
