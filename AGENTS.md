# Antiquarian — agent guide

The story of a codebase over time. Reconstruct the **why** behind code from the artifacts the forward dev process leaves behind: commits, PR descriptions, TODOs, co-change patterns.

Authoritative docs live at `/Users/tom/Documents/notes/tclancy/Dispatch/Projects/Antiquarian/` (Obsidian). Read those first when planning anything structural — issue **#60** ports them into `/docs` but until that lands, the Obsidian folder is canonical. Most recent state-of-the-world: `CONTINUATION.md` in that folder.

## Project ethos (the lens every decision passes through)

- **Telephone in reverse.** Forward dev compresses requirements → conversations → tickets → PRs → commits → code. Each hop loses signal. Antiquarian decompresses. Some loss is permanent — say so rather than confabulate.
- **Every layer is approximation.** The source signal was already approximate before any compression. `# FIXME` is often the most honest line in the file — an admission, not a note.
- **Confidence is a first-class output.** "Appears to have," "the evidence suggests," "the channel went dark here" — these are valid narrative outputs. Hallucinated certainty is worse than acknowledged ignorance.
- **Triangulation beats single-source.** Commit + PR + co-changed test + nearby TODO is stronger than any one alone.
- **Lossy regions are themselves signal.** Foreground them; don't paper over.
- **Assume good intentions.** Banned vocab in narrative output: `blame / fault / culprit / should have / mistake`. Required voice: `introduced / wrote / chose / appears to have / the evidence suggests`. Hemingway, not LinkedIn.
- **Build from scratch, informed by Repowise.** Don't fork. See [`docs/prior-art.md`](docs/prior-art.md) for the why.

## Architecture

```
antiquarian/
├── cli.py          # Typer entry points: survey, why, render, story, files, gallery
├── pipeline.py     # Orchestration & v1/v2 broadsheet routing
├── mining.py       # Single-pass `git log --reverse -M --numstat` (v2) + PyDriller `--follow` (v1)
├── admissions.py   # Comment & docstring TODO/FIXME/HACK/XXX/ASSUMPTION extractor (AST + tokenize)
├── triage.py       # Stage-0 file triage, adaptive module partitioning, budgets, Top-K diff selector
├── dossiers.py     # Progressive v2 synthesis (`index.md`, `modules/*.md`, `mysteries.md`, `answers.md`)
├── why.py          # On-demand file & symbol (`git log -L`) Why deep dives (`antiquarian why`)
├── prs.py          # Batched `gh api graphql` PR + closing-Issue enrichment (50 SHAs/call)
├── narrative.py    # Legacy v1 `claude -p` prompt builder + size-aware compressor (#36)
├── selection.py    # File selection (allow/block, --include/--exclude/--only)
├── cache.py        # SQLite at <repo>/.antiquarian/cache.db (v2 normalized tables + v1 commit_features)
├── profile.py      # build_acts, build_author_baselines, build_regions, build_co_changes
├── render_data.py  # Pull cache.db + v2/v1 artifacts into a render-ready dict (#40)
├── render_v2.py    # Derived v2 broadsheet + `[F*]`/`[R*]`/`[G*]`/`[M*]` inquiry cards
├── render.py       # Shared SVG atoms (time spine, lossy hatching, swimlane, marginalia)
├── todos.py        # Legacy v1 regex TODO/FIXME extraction via git blame
├── models.py       # MinedCommit, FileTouch, PrIssueRecord, CodeAdmission, CommitFeatures, …
└── backends.py     # AI backends (`google-ai` default via Gemini API / `agy --print`, anthropic-sdk, ollama, exo, claude-p)

verification/       # Z3 specs — 26 invariants proven (#22)
tests/              # pytest + Hypothesis (profiles: dev=30, ci=100, fuzz=1k, nightly=10k)
docs/               # Public canon — ethos, architecture, prior-art, visual-vocabulary, notes
```

## Survey output structure (v2)

`antiquarian survey` produces a progressive, linked Markdown tree under `<repo>/.antiquarian/` (`1 + len(modules)` single-turn LLM calls, digest-cached):
1. **`index.md` ("The History of What", `<= 450` words):** Pitch vs. `HEAD` reality, structural Acts, Dramatis Personae, and drill-down routing links.
2. **`modules/<slug>.md` ("The History of Why"):** `HEAD`-backward field guides per module with proportional word budgets, `[F*]` Chesterton's Fences, `[R*]` Scars & Regressions, `[G*]` Graveyard of Abandoned Ideas, and co-change/test couplings.
3. **`mysteries.md`:** Numbered `[M1..Mn]` unsolved anomalies with surviving evidence and competing hypotheses. Maintainers can answer items in optional `.antiquarian/answers.md` to fold oral history into documented Fences on subsequent runs.
4. **`files/<safe_name>.md` (on demand via `antiquarian why <file[:symbol]>`):** File-level or symbol-level (`git log -L`) deep dives, backlinked from their parent module guide.

## Commands

```bash
uv run antiquarian survey                 # progressive v2 survey (index.md, modules/*.md, mysteries.md)
uv run antiquarian why <file[:symbol]>    # on-demand file or function/class Why deep dive
uv run antiquarian render                 # derived HTML+SVG broadsheet & inquiry cards
uv run antiquarian story <file>           # legacy v1 single-file chronological narrative
uv run antiquarian files                  # show file selection
uv run pytest                             # default Hypothesis profile=dev
HYPOTHESIS_PROFILE=ci uv run pytest       # CI profile
uv run pre-commit run --all-files         # ruff + standard hooks
```

## Working conventions

- **Python 3.13+, uv only.** Never `pip` / `poetry`. Use `uv add` / `uv run`.
- **Pre-commit + pre-push are enforced.** After clone: `uv run pre-commit install && uv run pre-commit install --hook-type pre-push`. The pre-push hook runs `pytest` — bots and humans must pass tests before pushing (closes #59).
- **Voice rules apply to commits and PR bodies too**, not just narrative output. No "fixed dumb bug" energy.
- **Branch prefix `claude/`** for agent work. Tom uses unprefixed branches.
- **Mint dispatch-bot token before any GitHub op** (`eval "$(dispatch mint-token 2>/dev/null)" || true`) so attribution stays clean.
- **Cache is keyed by `(commit_sha, file_path)`.** Schema changes need migrations — see PR #57 for the pattern.
- **Project-native UIDs alongside backend identifiers** (git SHA, jj change-id) — added day-one, painful to retrofit.

## Known load-bearing facts

1. **`claude -p` has unknown hang triggers.** PR #17's sanitizer covers known patterns; the real mechanism is **byte-count** (see #36 — supersedes #16). HTTPLog.swift has a separate small-prompt structural trigger (#34) that is not byte-size related.
2. **Sanitizer/compressor split.** `_sanitize_for_claude` strips trailers (cheap belt-and-suspenders); the real fix is a size-aware prompt compressor — that's #36.
3. **Three eyeball-test repos** for empirical validation: `itguy`, `BetterBlue`, `comictagger`. Tom adds `groundenergy` once he digs up the archive.

## What NOT to do

- Don't fork Repowise — see `06 - Repowise Evaluation.md`.
- Don't precompute "divisiveness" or "tone of voice" metrics — let synthesis derive them from prose. Punted deliberately from #2.
- Don't make Pass 2 depend on Pass 3 of the multi-pass design (#54) — they stand alone.
- Don't let a broadsheet atom depend on JavaScript to convey its data — the static page must be complete (JS-off, assistive-readable); interactivity is additive (progressive enhancement). Literal print-to-paper is a nice-to-have, not a rule (#40 demoted 2026-07-01). SVG atoms stay static; interactive affordances live in the HTML wrapper.
- Don't treat any single artifact as ground truth — that's the whole project thesis.
- Don't strip `# TODO` / `# FIXME` from narrative input. They carry disproportionate signal weight.
- Don't answer or implement an arc-tier / information-density ticket (#149, #112, #121, #127, #150, and consumers #136/#119) in isolation. Read [`docs/arc-tier-and-density.md`](docs/arc-tier-and-density.md) first and confirm the ticket's upstream dependency is resolved — several were scoped in a vacuum and their answers can contradict.
- Don't rename "arc" → "scene" across the codebase. Considered and declined 2026-07-01: story-page prose (`## Major arcs`, `Arc N — …`) is LLM-generated and says "arc", and the internal identifiers are all `arc-*` / `data-arc-slug`. Renaming only the reader-facing panel strings would split the vocabulary (panel "scene" vs prose "arc"). The Act→scene *relationship* from #149 is already conveyed by nesting arcs under their Act ("the arcs within each"); the concept lands without a string-replace. "arc" stays the noun.
