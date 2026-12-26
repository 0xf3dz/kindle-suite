# Kindle Suite

Personal toolkit for Kindle and KOReader — building daily news editions, offline AI book glossaries, and local EPUB-to-AZW3 transfers — maintained by a self-hosted autonomous CI, cold-review, and self-healing pipeline.

| Component | Location | What it does |
| --- | --- | --- |
| [Kindle Brief](#kindle-brief) | `kindle-brief/` | Builds a daily newspaper-style EPUB from RSS/web feeds, BOM/Open-Meteo weather, and surf forecasts, with optional Send-to-Kindle SMTP delivery. |
| [Book Glossary](#book-glossary) | `glossary/`, `koreader/` | Generates spoiler-aware offline book glossaries and delivers them with the EPUB to a custom KOReader Lua plugin over SSH, plus an optional live Wi-Fi lookup server. |
| [EPUB to AZW3](#epub-to-azw3) | `app.py`, `setup`, `run` | Local-network macOS converter (pinned Calibre 8.5.0) with a minimal keyboard UI for downloading AZW3 books on Kindle over Wi-Fi. |
| [Autonomous CI & Self-Healing](#autonomous-ci--self-healing) | `scripts/`, `.github/workflows/` | Cached offline Docker E2E, cryptographically signed cold AI PR reviews, bounded auto-revisions, and automatic self-healing PRs when live feeds or weather endpoints break. |

---

## Kindle Brief

Builds a clean, ad-free daily EPUB directly from publisher RSS/Atom feeds, web articles, weather (BOM / Open-Meteo), and surf forecasts — no AI summaries.

```sh
cd kindle-brief
uv run --locked kindle-brief build --dry-run   # preview EPUB in out/ without sending email
uv run --locked kindle-brief run               # build and send via SMTP (.env)
```

Configure feeds, budgets, and timezone in `kindle-brief/sources.yaml` and SMTP credentials in `.env` (see `.env.example`, kept outside Git in production via `--env-file`, `--state`, and `--health-out`).

## Book Glossary

Builds an edition-locked, spoiler-aware offline glossary (`book.epub.glossary.json`) alongside an EPUB and deploys both to a Kindle running KOReader via SSH. An optional self-hosted HTTP service (`POST /define`) handles live lookups over Wi-Fi and caches answers in SQLite on both the Kindle and server. While reading, open the top menu → Search → **Book Glossary** to browse A–Z, categories, saved definitions, search terms/aliases/definitions offline, or jump to Vocabulary Builder when enabled.

```sh
python3 -m glossary install                        # install KOReader plugin over SSH
python3 -m glossary send "/path/to/book.epub"      # build glossary + send EPUB to Kindle
python3 -m glossary serve --database ~/defs.db     # optional live Wi-Fi definition server
```

Requires Python 3.11+, KOReader, an SSH alias (`kindle` by default, override with `--host`), and `omp` configured for model access.

## EPUB to AZW3

Converts EPUB files to AZW3 locally on macOS using a pinned Calibre 8.5.0 install (stored outside Git in `.tools/`) and serves only converted files over local Wi-Fi.

<p align="center">
  <img src="assets/imports-2.png" width="49%" alt="Command selection screen">
  <img src="assets/imports-1.webp" width="49%" alt="Kindle download commands">
</p>

```sh
./setup          # one-time download and SHA-256 verification of Calibre 8.5.0
./run            # start local converter UI on port 8787 (--port, --host, --no-open)
```

## Autonomous CI & Self-Healing

Every change to `main` goes through isolated tests and an independent, cryptographically signed cold review running on a private VPS — with zero laptop dependency and automatic recovery when production feeds break.

```mermaid
flowchart LR
    Dev["Push / git submit"] --> E2E["GitHub Actions: Suite E2E (GHCR cached Docker / docs fast-path)"]
    Dev --> Review["VPS Cold Reviewer (parallel, tool-less, Ed25519 signed)"]
    E2E -->|pass| Merge["Protected Merge to main"]
    Review -->|approve| Publish["GitHub Actions: review.yml (verifies sig)"]
    Publish --> Merge
    Review -->|changes requested| Revise["VPS Auto-Reviser (max 2 attempts)"]
    Revise -->|verified fix| Dev
    Revise -->|limit / trusted file| Owner["Escalate to Owner"]
    Cron["VPS Daily Brief Cron"] -->|2x failure in health.json| Heal["VPS Brief Healer (offline replay)"]
    Heal -->|opens PR| Dev
```

### Key design choices

- **Fast, single E2E + parallel review**: GitHub Actions (`Suite E2E`, `.github/workflows/checks.yml`) skips Docker on plain docs-only PRs and pulls a prebuilt content-hashed image from GHCR (`ghcr.io/<repo>/checks:<hash>`) for code PRs, running `make check` inside `--network=none`. The VPS cold reviewer runs immediately in parallel (protected `main` enforces both checks).
- **Cryptographic review boundary**: The VPS review worker (`scripts/review_worker.py`) runs tool-less with no host credentials or author context, signs the verdict with an Ed25519 key kept outside Git, and dispatches `review.yml`. Only `github-actions[bot]` on `main` verifies the signature and posts the required native GitHub approval.
- **Bounded auto-revision & zero-idle polling**: A single combined VPS service (`scripts/review_worker.py` + `scripts/revision_worker.py`) uses conditional ETag polling (`304 Not Modified`, zero `git fetch` when no PRs are open). Blocked non-trusted PRs get up to 2 automatic tool-less revision attempts verified in offline Docker before escalating to the owner.
- **Self-healing production feeds**: The daily VPS cron writes a structured `health.json` outside Git. On persistent failures (2+ consecutive runs), `scripts/brief_healer.py` proposes a scoped fix inside `kindle-brief/`, verifies it with offline Docker E2E and offline replay of trusted public-IP fetches, and opens a PR into the standard cold-review flow. SMTP credential errors alert the owner without editing code.

### Submitting changes

Install the submit alias once per clone (runs `scripts/submit.py` strictly from `origin/main` in isolated Python mode):

```sh
git config --local alias.submit '!git fetch origin main && git show origin/main:scripts/submit.py | python3 -I -'
```

Create a branch from `origin/main`, commit, and run `git submit`. Changes to trusted CI/workflow files (`.github/workflows/`, `scripts/{submit,publish,review_worker,revision_worker,brief_healer}.py`, `scripts/checks.Dockerfile`, `kindle-brief/pyproject.toml`, `kindle-brief/uv.lock`) require explicit owner clearance (`git config --local suite.workflowClearance "$(git rev-parse HEAD)"`) locally and on the VPS before submission and review.
