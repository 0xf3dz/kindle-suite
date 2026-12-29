# Kindle Suite

Personal toolkit for Kindle and KOReader — building daily news editions, offline AI book glossaries, and local EPUB-to-AZW3 transfers — maintained by a self-hosted autonomous CI, cold-review, and self-healing pipeline.

| Component | Location | What it does |
| --- | --- | --- |
| [Kindle Brief](#kindle-brief) | `kindle-brief/`, `koreader/dailybrief.koplugin/` | Builds a daily newspaper-style EPUB from RSS/web feeds, BOM/Open-Meteo weather, and surf forecasts, auto-synced into KOReader (`/mnt/us/news/`) over HTTPS (or optional SMTP). |
| [Book Glossary](#book-glossary) | `glossary/`, `koreader/bookglossary.koplugin/` | Generates spoiler-aware offline book glossaries and delivers them with the EPUB to a custom KOReader Lua plugin over SSH, plus an optional live Wi-Fi lookup server. |
| [EPUB to AZW3](#epub-to-azw3) | `app.py`, `setup`, `run` | Local-network macOS converter (pinned Calibre 8.5.0) with a minimal keyboard UI for downloading AZW3 books on Kindle over Wi-Fi. |
| [Autonomous CI & Self-Healing](#autonomous-ci--self-healing) | `ops/`, `.github/workflows/` | Zero-dependency Go binary (`kindle-ops`) for parallel cold AI PR reviews, bounded auto-revisions, and self-healing feed/weather PRs, paired with GHCR-cached offline Docker E2E. |

---

## Kindle Brief

Builds a clean, ad-free daily EPUB directly from publisher RSS/Atom feeds, web articles, weather (BOM / Open-Meteo), and surf forecasts — no AI summaries.

```sh
cd kindle-brief
uv run --locked kindle-brief build --dry-run                       # preview EPUB in out/
uv run --locked kindle-brief build --out-dir ~/issues --keep-issues 7  # build for KOReader sync
uv run --locked kindle-brief run                                   # optional Send-to-Kindle SMTP
```

To deliver editions straight into KOReader's `/mnt/us/news/` folder over Wi-Fi (no Amazon email):

```sh
BRIEF_TOKEN=<secret> kindle-ops serve-brief --port 8792 --dir ~/.local/share/kindle-brief/issues
BRIEF_TOKEN=<secret> kindle-ops install-brief --url https://your-host/brief --host kindle --dir /mnt/us/news --keep 7
```

`dailybrief.koplugin` verifies TLS SANs and SHA-256 checksums, writes EPUBs atomically into `/mnt/us/news/`, prunes older issues, and also adds a manual **Sync Daily Brief** item under Tools. Configure feeds, budgets, and timezone in `kindle-brief/sources.yaml` (keeping state, health, and tokens outside Git via `--env-file`, `--state`, and `--health-out`).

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
- **Cryptographic review boundary**: The Go `kindle-ops` binary (`ops/cmd/kindle-ops`) runs tool-less with no host credentials or author context, signs the verdict with an Ed25519 key kept outside Git, and dispatches `review.yml`. Only `github-actions[bot]` on `main` (`kindle-ops publish`) verifies the signature and posts the required native GitHub approval.
- **Bounded auto-revision & zero-idle polling**: `kindle-ops poll` combines review and revision in a single VPS service using native HTTP ETag polling (`304 Not Modified`, zero `git fetch` when idle). Blocked non-trusted PRs get up to 2 automatic tool-less revision attempts verified in offline Docker before escalating to the owner.
- **Self-healing production feeds**: The daily VPS cron writes a structured `health.json` outside Git. On persistent failures (2+ consecutive runs), `kindle-ops heal` proposes a scoped fix inside `kindle-brief/`, verifies it with offline Docker E2E and offline replay of trusted public-IP fetches, and opens a PR into the standard cold-review flow. SMTP credential errors alert the owner without editing code.

### Submitting changes

Create a branch from `origin/main`, commit, and run `kindle-ops submit` (or install `git submit` pointing at the compiled `kindle-ops` binary). Changes to trusted CI/workflow files (`.github/workflows/`, `ops/`, `scripts/checks.Dockerfile`, `kindle-brief/pyproject.toml`, `kindle-brief/uv.lock`) require explicit owner clearance (`git config --local suite.workflowClearance "$(git rev-parse HEAD)"`) locally and on the VPS before submission and review.
