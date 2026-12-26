# Changelog

## Unreleased

- Send each EPUB with an offline KOReader glossary. Save new definitions for repeat use without Wi-Fi.

- Use `git submit` to test a change locally and open or update a pull request.
- Require a fresh agent review and the GitHub end-to-end tests before merge to `main`.
- Test the brief and book conversion without delivery to a real Kindle.

- Renamed the repository to Kindle Suite. The converter still uses `./setup` and `./run` at the repository root.
- Added Kindle Brief for EPUB news editions with local forecasts, article history and optional email delivery.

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
