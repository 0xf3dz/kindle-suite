# Changelog

## Unreleased

- Added an in-reader **Book Glossary** menu in KOReader (Search menu) to browse terms A–Z, by category, saved definitions, and offline search.
- Added a self-hosted VPS CI and self-healing pipeline:
  - Cached offline Docker E2E (`Suite E2E`) on GitHub Actions with symlink-safe Git-blob staging.
  - Tool-less VPS cold PR reviewer (`scripts/review_worker.py`) with Ed25519-signed receipts verified by `review.yml` (`scripts/publish.py`).
  - Bounded automatic PR revision worker (`scripts/revision_worker.py`, up to 2 attempts) combined with review in a single zero-idle-fetch ETag poller.
  - Self-healing daily brief monitor (`scripts/brief_healer.py`) with structured `health.json` diagnostics and offline replay verification.
- Added offline, spoiler-aware KOReader book glossaries (`glossary/`, `koreader/bookglossary.koplugin`) with an optional live Wi-Fi lookup service.
- Renamed the repository to Kindle Suite and added Kindle Brief (`kindle-brief/`) for daily news EPUBs with local weather/surf forecasts and optional SMTP delivery.

## 0.2.0

- Replaced the graphical page with a basic command-line style interface.
- Added `import .epub`, `view imports`, and `back` commands.
- Added a persistent list of converted books and their Kindle addresses.
- Added a separate `>` cursor with Up Arrow, Down Arrow, and Enter controls.

## 0.1.0

- Added a local EPUB-to-AZW3 conversion service.
- Pinned the conversion engine to calibre 8.5.0.
- Added a drag-and-drop browser interface.
- Added short local-network download addresses for Kindle.
- Added EPUB validation, upload limits, and conversion error messages.
