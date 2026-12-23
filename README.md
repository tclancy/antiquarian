# Antiquarian

> Software development is a forward Telephone game: requirements → conversations → specs → tickets → PRs → commits → code. Each hop loses signal. Antiquarian runs Telephone backwards.

Given the surviving artifacts of a codebase — commits, PR descriptions, code, TODOs, co-change patterns — Antiquarian reconstructs as much of the original signal as it can, and is honest about the parts that are gone forever.

The point isn't another git-history visualizer. The point is the **why**: why was this written, why did it survive a decade of churn, why is the `# TODO` from 2014 still there. The forward dev process compresses *why* out of the artifacts that persist. Antiquarian decompresses.

## Status

Antiquarian v2 ships a progressive, `HEAD`-backward archaeological pipeline:

- **`antiquarian survey`** — mines git history in a single pass, enriches PRs and closing issues via batched GraphQL, partitions active code into architectural modules (skipping boilerplate and vendored drops), and writes a concise linked Markdown tree (`1 + len(modules)` single-turn LLM calls, digest-cached):
  - `.antiquarian/index.md` — 1-screen **History of What** (`<= 450` words)
  - `.antiquarian/modules/<slug>.md` — **History of Why** field guides (`[F*]` Chesterton's Fences, `[R*]` Scars & Regressions, `[G*]` Graveyard)
  - `.antiquarian/mysteries.md` — `[M1..Mn]` Unsolved Mysteries (resolved via optional `.antiquarian/answers.md` oral history)
- **`antiquarian why <file[:symbol]>`** — on-demand file or function/class (`git log -L`) deep dives written to `.antiquarian/files/`
- **`antiquarian render`** — zero-CDN, static-complete HTML+SVG broadsheet and inquiry cards under `.antiquarian/render/`

### Choosing an AI backend

Synthesis is pluggable (#91). Pick a backend with `--backend` on `survey`/`why`/`story`,
or set `ANTIQUARIAN_BACKEND`; precedence is `--backend` flag → env var → default.

| Backend | Select with | Needs |
|---------|-------------|-------|
| `google-ai` *(default)* | nothing | `GEMINI_API_KEY` / `GOOGLE_API_KEY` (REST API), or `agy` CLI on PATH (`agy --print`) |
| `anthropic-sdk` | `--backend anthropic-sdk` | `uv sync --extra anthropic` + `ANTHROPIC_API_KEY` |
| `ollama` | `--backend ollama` | `uv sync --extra ollama` + a running `ollama serve` |
| `exo` | `--backend exo` | `uv sync --extra exo` + a running [Exo](https://github.com/exo-explore/exo) cluster |
| `claude-p` | `--backend claude-p` | the `claude` CLI on PATH (single-turn `--tools ""`) |

```bash
antiquarian survey                                        # default google-ai backend
antiquarian why httpx/_client.py:Client.send              # symbol-level Why deep dive
ANTIQUARIAN_BACKEND=ollama antiquarian survey             # local model
antiquarian survey --backend anthropic-sdk                # BYO Anthropic API key
```

Models are overridable: `ANTIQUARIAN_GOOGLE_MODEL` (default `gemini-2.5-pro` on REST API; `ANTIQUARIAN_AGY_MODEL` on `agy --print`), `ANTIQUARIAN_ANTHROPIC_MODEL` (default `claude-sonnet-4-6`),
`ANTIQUARIAN_OLLAMA_MODEL` (default `llama3.1`), and `ANTIQUARIAN_EXO_MODEL`
(default `llama-3.2-3b`). Exo talks OpenAI-over-HTTP; point it at another node
with `ANTIQUARIAN_EXO_BASE_URL` (default `http://localhost:52415/v1`). API keys
come from the environment only — never a flag, never logged.

## Getting started

### Use it against your own repos

`uv tool install` puts the `antiquarian` CLI on your PATH so it works from any directory. Use `--editable` while the project is still moving so a `git pull` here lights up in every checkout you run it against:

```bash
uv tool install --editable /path/to/this/checkout
```

Then, from any repo:

```bash
cd /path/to/some/other/repo

antiquarian survey                           # progressive v2 survey (index, modules, mysteries)
antiquarian why src/main.py:handle_request   # on-demand file or symbol Why deep dive
antiquarian render                           # self-contained HTML+SVG broadsheet
```

Output lands under `<that-repo>/.antiquarian/`. After a `git pull` here, `uv tool upgrade antiquarian` if entry-point shims got stale (rarely needed for editable installs).

### Build a gallery of broadsheets

A *gallery* is a precomputed, self-contained site of broadsheets for several repos — the free, no-auth artifact a curious visitor sees before running anything (the #86 "Option B" adoption surface). It is driven by a `gallery.toml` manifest (see [`examples/gallery.toml`](examples/gallery.toml)):

```bash
# Survey + render every repo in the manifest into its render_dir.
# Clones each repo (full history — antiquarian mines it), then prints a cost
# estimate and asks before spending any tokens. Idempotent: already-rendered
# repos are skipped unless --force.
antiquarian gallery generate -m gallery.toml          # interactive confirm
antiquarian gallery generate -m gallery.toml --yes    # headless (CI)

# Assemble the rendered broadsheets into one illuminated Pages site.
antiquarian gallery build -m gallery.toml -o gallery/
```

`generate` is the expensive, API-key half (one `claude -p` call per file per repo); `build` is free and idempotent. Splitting them keeps the cheap assembly testable and the one-time generation cost something you run deliberately, not on every push.

### Or work on Antiquarian itself

```bash
uv sync --all-groups
uv run pre-commit install
uv run pre-commit install --hook-type pre-push

uv run pytest
uv run antiquarian story path/to/some/file.py    # run against the repo you're in
```

`uv run` resolves against the *current directory's* venv — so `uv run antiquarian survey` only works from inside an antiquarian checkout that has the package installed in its venv. Use the `uv tool install` path above for anywhere else.

### Render in CI (GitHub Action)

Antiquarian ships a reusable composite Action ([`action.yml`](action.yml)) so any repo can render and publish its broadsheet without copy-pasting workflow steps:

```yaml
# .github/workflows/antiquarian.yml
on:
  push:
    branches: [main]
    paths: ['.antiquarian/**']
  pull_request:
    paths: ['.antiquarian/**']

permissions:
  contents: write
  pull-requests: write

jobs:
  render:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: tclancy/antiquarian@v1     # pin a tag in production; @main for beta testers
        with:
          github-token: ${{ secrets.GITHUB_TOKEN }}
```

On push to your default branch it renders from committed `.antiquarian/` data and publishes to GitHub Pages; on PRs it uploads the broadsheet as an artifact and comments a download link. It is **render-only** — story/survey generation goes through `claude -p` locally, so run `antiquarian survey` and commit `.antiquarian/` first. Inputs (`render`, `publish`, `comment-on-pr`, `version`, `artifact-retention-days`, …) are documented in `action.yml`. See [`examples/github-actions-antiquarian.yml`](examples/github-actions-antiquarian.yml) for the full annotated copy.

## Docs

| File | What it covers |
|------|----------------|
| [`docs/ethos.md`](docs/ethos.md) | Telephone-in-reverse, every-layer-is-approximation, voice rules — the lens every decision passes through. |
| [`docs/architecture.md`](docs/architecture.md) | File map, multi-pass design (Parliament of Owls), survey output structure, render pipeline. |
| [`docs/prior-art.md`](docs/prior-art.md) | Research findings on Mining Software Repositories, local LLM viability, and the Repowise evaluation that landed us on "build from scratch, informed by Repowise." |
| [`docs/visual-vocabulary.md`](docs/visual-vocabulary.md) | The commitments baked into the broadsheet renderer — lossy hatching, dual-axis timeline, palette, typography. |
| [`docs/notes.md`](docs/notes.md) | Warnings about AI-written corpora, future-idea backlog, candidate signals. |
| [`AGENTS.md`](AGENTS.md) | Agent-facing guide. Conventions, current Dispatch-bot status, what not to do. |
| [`examples/`](examples/) | Template snippets for automating Antiquarian against your repo — pre-push hook, GitHub Actions workflow. |

Working notes and the running session log live in Obsidian — these `docs/` files are the canon.

## License

AGPL-3.0. The reasoning is in `docs/ethos.md`.
