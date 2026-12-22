# Design: Antiquarian v2 — Progressive "What → Why" Archaeology

- **Date:** 2026-12-22
- **Branch:** `claude/v2-why-spike` (validated by `antiquarian/spike_v2.py` against `Comix-CBR-Server`)
- **Status:** Locked with Tom (requirements 1–6 + design forks 1–3 confirmed).

---

## 1. Core Thesis & What Changed from v1

Antiquarian v1 proved two things empirically:
1. **The codebase-wide survey ("History of What") works** — Acts/eras, co-change coupling, and Dramatis Personae orient a reader quickly.
2. **Per-file chronological biographies fail on both cost and signal** — running one full-harness agent turn per tracked file burned ~117 sessions on `httpx` (writing 6 KB essays on 0-byte `py.typed` files) while hiding `HEAD` code and diffs behind a 6,500-byte prompt ceiling, producing dressed-up `git log` summaries of *What* instead of *Why*.

**Antiquarian v2 splits the problem by zoom level and reverses the direction of time:**

- **Top level (`index.md` + Broadsheet landing) = The History of *What*:** One fast, scannable map of what the repository is, its structural eras (`Acts`), its module topology, and who built it (`1` single-turn LLM call).
- **Module level (`modules/<slug>.md`) = The History of *Why*:** Works **backwards from `HEAD`** (line-numbered `HEAD` code + multiline blamed comment/docstring admissions + top inflection/opaque diffs + PR & linked Issue threads + in-repo notes) to document **Chesterton's Fences**, **Broken Seams/Regressions**, and **Graveyard Reversals** (`1` single-turn LLM call per active code module).
- **First-class Mysteries (`mysteries.md`):** Concrete `HEAD` or diff anomalies whose *What* is visible in git, paired with the competing *Why* hypotheses the surviving record cannot disambiguate — plus an optional stateless `.antiquarian/answers.md` oral-history file where maintainers can record answers that promote mysteries into Chesterton's Fences on subsequent runs.
- **File / Symbol level (`files/<safe_path>.md`) = On-Demand Deep Dive (`antiquarian why <path[:symbol]>`):** Never run in bulk during `survey`; invoked in `1` call only when a human or coding agent drills into a specific file or function.

---

## 2. Locked Product Principles (Settled with Tom, 2026-12-22)

1. **Keep the visual surface as a derived "anti-glaze" hook (Phase 5 follow-on, not deleted):**
   - Raw walls of AI-generated Markdown make a reader's eyes glaze over immediately. Antiquarian needs a visual hook that makes and keeps the promise: *"Pay attention to me and I will give you actual human-digestible information."*
   - `render.py` and `render_data.py` remain in the tree untouched during Phases 1–4. Once the v2 data layer and tightly budgeted drill-down docs are live, **Phase 5 re-derives the visual broadsheet directly from v2's structured atoms** (deterministic timeline/Acts, module map, numbered Fences `F1..Fn`, Graveyard items `G1..Gn`, and Mystery cards `M1..Mn`) rather than designing visual widgets first and regex-scraping prose headings to feed them.
2. **Proportional verbosity & "Archaeology, Not Static Linting":**
   - Every generated document enforces a strict word ceiling scaled deterministically from active LoC and commit count. A 450-LoC / 36-commit project gets a `<= 450`-word `index.md` and a `<= 500`-word module guide — never a 3,800-word dump.
   - **Negative constraint:** The historian is *not* a linter or static code auditor. Routine bugs, unused imports, typos, or PEP 8 nits without historical provenance are excluded. An issue in `HEAD` earns ink only if git history proves a regression of prior working behavior, a half-completed migration, an environment shift, or an unsolved mystery (`mysteries.md`).
3. **Progressive multi-document drill-down:**
   - `antiquarian survey` writes a small linked tree (`index.md` → `modules/<slug>.md` + `mysteries.md`). Per-file and per-symbol stories run strictly on demand via `antiquarian why <file[:symbol]>`.
4. **Stateless oral-history loop (`.antiquarian/answers.md`):**
   - No daemon, no server, no interactive state DB. If `<repo>/.antiquarian/answers.md` exists in the target repository, Stage 2 reads it as primary human testimony so answered mysteries graduate into documented Chesterton's Fences.
5. **Google AI default backend, zero hidden multi-turn tool loops:**
   - Default backend is `google-ai` (`GeminiAPIBackend` over stdlib HTTPS when `GEMINI_API_KEY` or `GOOGLE_API_KEY` is set; `AgyPBackend` via single-turn `agy --print` in an isolated empty CWD otherwise).
   - `anthropic-sdk`, `ollama`, and `exo` stay supported; legacy `claude-p` enforces `--tools ""` so headless runs can never silently burn multi-turn `Read` loops.

---

## 3. Data & File Layout Specification

### 3.1 Generated Artifact Tree (`<repo>/.antiquarian/`)

```text
<repo>/.antiquarian/
├── cache.db                 # Normalized v2 SQLite cache (commits, file_touches, prs_issues, dossiers)
├── answers.md               # Optional human-authored answers to mysteries (tracked in git if desired)
├── index.md                 # Stage-1 Repo "What" Summary + relative links (200–450 words)
├── mysteries.md             # First-class Unsolved Mystery Questions (M1..Mn)
├── modules/
│   └── <module_slug>.md     # Stage-2 HEAD-backward "Why" Field Guide (250–1,100 words, proportional)
├── files/
│   └── <safe_path>.md       # On-demand `antiquarian why <file[:symbol]>` deep dives
└── render/                  # Phase-5 derived visual broadsheet + drill-down HTML cards
```

### 3.2 Normalized SQLite Schema (`cache.db` v2)

Replaces v1's `(sha, file_path)`-duplicated `commit_features` table (which stored repo-wide `commit.insertions` on every file row and re-queried GitHub PRs once per touched file):

```sql
CREATE TABLE IF NOT EXISTS commits (
    sha TEXT PRIMARY KEY,
    uid TEXT NOT NULL,
    jj_change_id TEXT,
    jj_commit_id TEXT,
    author TEXT NOT NULL,
    author_email TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    hour_of_day INTEGER NOT NULL,
    day_of_week INTEGER NOT NULL,
    message TEXT NOT NULL,
    is_revert INTEGER NOT NULL DEFAULT 0,
    binge_minutes INTEGER
);

CREATE TABLE IF NOT EXISTS file_touches (
    sha TEXT NOT NULL REFERENCES commits(sha),
    file_path TEXT NOT NULL,
    old_path TEXT,
    additions INTEGER NOT NULL,
    deletions INTEGER NOT NULL,
    PRIMARY KEY (sha, file_path)
);

CREATE TABLE IF NOT EXISTS prs_issues (
    sha TEXT PRIMARY KEY REFERENCES commits(sha),
    pr_number INTEGER,
    pr_title TEXT,
    pr_body TEXT,
    issues_json TEXT NOT NULL DEFAULT '[]'  -- [{number, title, body}]
);

CREATE TABLE IF NOT EXISTS dossiers (
    scope_key TEXT PRIMARY KEY,             -- 'index' | 'mysteries' | 'module:<slug>' | 'why:<path>[:<sym>]'
    input_digest TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    markdown TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
```

### 3.3 Stage-0 Deterministic Triage & Diff Selection

1. **File Partitioning (`triage.py`):**
   - `boilerplate` (`0` LLM calls): `.gitignore`, `.mailmap`, lockfiles, `LICENSE*`, `CNAME`, `py.typed`, `requirements*.txt`, `*.example`, `*.conf`/`*.ini`, `.pbxproj`, empty `__init__.py`, static templates `<= 60` lines.
   - `context_docs` (`0` standalone essays; fed as intent ground truth): `README*`, `notes*`, `TODO*`, `CHANGELOG*`, `docs/**/*.{md,rst,txt}`.
   - `vendored_code` (`0` standalone essays; header/docstring provenance fed as dependency context): explicit `__author__` mismatching all git committers of that file, or single bulk-drop commit (`>= 200` lines, `0` deletions, `1` total commit in a `>= 5`-commit repo).
   - `modules`: active code files grouped by package/subsystem directory (with small test-only sibling folders folded into their target module when single-module, or paired alongside their coupled source module).

2. **AST / Tokenizer Comment & Docstring Admissions (`admissions.py`):**
   - Python files scanned via stdlib `tokenize` (for contiguous `#` blocks) and `ast` (with `SyntaxWarning` suppressed and regex fallback for Python 2 files) so multiline `TODO`/`FIXME`/`HACK`/`XXX`/`ASSUMPTION` explanations stay intact while non-docstring string literals (such as prompt templates) are never misclassified as technical debt.
   - Blamed via `git blame --porcelain -L` to attach `(introduced_sha, author, age_days)`.

3. **Bounded Top-K Inflection Diff Selector (`top_k = 20` per module):**
   - Small modules (`<= 25` touching commits) receive all touching diffs.
   - Larger modules rank touching commits deterministically and attach unified diffs (`git show <sha> -- <module_files>`) for the top `20` across four buckets:
     1. **Blame-anchored opaque commits:** Commits owning surviving `HEAD` lines whose message is `<= 35` chars or matches generic filler (`fix`, `cleanup`, `wip`, `stuff`, `no idea`, `updates`).
     2. **Graveyard candidates:** Reverts (`is_revert`) and high-deletion commits (`module_deletions >= 20`).
     3. **Structural outliers:** Module birth/rename commits and `z > 1.5` module-churn outliers.
     4. **Admission & Issue anchors:** Commits that planted a surviving `TODO`/`FIXME` or close a linked GitHub Issue.
   - All remaining module commits appear in a 1-line chronological numstat table so no timeline gap is created by compression.

### 3.4 Proportional Word Budgets

| Scope | Condition | Hard Target Ceiling | Item Caps |
| :--- | :--- | :--- | :--- |
| `index.md` | Any repo | `200–450` words | `1–5` Acts, `1` line/module, `<= 10` named personas |
| `modules/<slug>.md` | Small (`< 600` LoC or `< 30` module commits) | `250–450` words | Top `3–5` Fences, `1–3` Regressions/Graveyard items |
| `modules/<slug>.md` | Medium (`600–3,000` LoC) | `450–750` words | Top `5–8` Fences, `2–5` Regressions/Graveyard items |
| `modules/<slug>.md` | Large (`> 3,000` LoC) | `750–1,100` words | Top `8–12` Fences, `3–7` Regressions/Graveyard items |
| `mysteries.md` | Repo-wide | `40–75` words per mystery | `2–8` mysteries (`M1..Mn`), omitted if `0` genuine mysteries |
| `files/<path>.md` | On-demand `why <file[:symbol]>` | `200–600` words | Scoped strictly to requested file or symbol |

---

## 4. Structured Section Contracts (Enabling Phase-5 Visual Derivation)

To ensure Phase 5 can render human-digestible visual cards and cross-links **without brittle prose-guessing**, every v2 Markdown artifact uses stable, machine-parseable item headings that also read naturally as plain Markdown:

- **In `modules/<slug>.md`:**
  - `### [F1] <Short Fence Title> (\`file.py:106-140\`, \`8b793ffc\`)`
  - `### [R1] <Short Broken Seam / Regression Title> (\`file.py:379\`, \`41d919b8\`)`
  - `### [G1] <Short Graveyard / Reversal Title> (\`b8a11622\` → \`6317e7fd\`)`
- **In `mysteries.md`:**
  - `### [M1] <Direct Question to Ask the Author?> (\`file.py:379\`, \`41d919b8\`)`
  - Followed by `**Evidence:** ...` and `**Hypotheses:** ...`
- **In `.antiquarian/answers.md` (user-authored, optional):**
  - Any `## M1` or `## file.py:379` heading followed by freeform notes is matched and injected into the next synthesis pass.

---

## 5. Phased Delivery Plan

- **Phase 1 — Foundation (`backends`, `cache` v2, single-pass `mining`, multiline `admissions`):** Flip default backend to `google-ai`, lock `claude-p` with `--tools ""`, add normalized SQLite tables alongside v1 compatibility, and land single-pass git mining + string-literal-safe admission extraction.
- **Phase 2 — Triage, Top-K Diff Selection & Batched GitHub PR+Issue GraphQL (`triage`, `prs`):** Extract Stage-0 classification, blame-anchored top-K diff selection, and batched `gh api graphql` fetching PRs + closing Issues in 1–3 requests per repo.
- **Phase 3 — Multi-Doc Proportional Synthesis (`survey` v2 + `answers.md`):** Emit linked `.antiquarian/index.md`, `modules/<slug>.md`, and `mysteries.md` with enforced proportional word budgets and structured `[F1]`/`[G1]`/`[M1]` item anchors; retire `spike_v2.py`.
- **Phase 4 — On-Demand `antiquarian why <file[:symbol]>`:** Line-range (`git log -L`) and file-level (`--follow`) on-demand deep dives writing `.antiquarian/files/<safe_name>.md` and linking back into parent module docs.
- **Phase 5 — Re-Derived Visual Hook (`render` v2):** Design session with Tom first, then re-derive the broadsheet HTML/SVG landing and drill-down Fence/Graveyard/Mystery cards directly from `cache.db` v2 + `[F*]`/`[G*]`/`[M*]` blocks (retiring v1's regex arc-scraper).
