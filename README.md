# Kindle Suite

| Tool | Location | Purpose |
| --- | --- | --- |
| [Book glossary](#book-glossary) | `glossary/`, `koreader/` | Send an EPUB and its offline glossary to KOReader over SSH. |
| [Kindle Brief](#kindle-brief) | `kindle-brief/` | Build a newspaper-style EPUB from news feeds and forecasts. |
| [EPUB to AZW3](#epub-to-azw3) | Repository root | Convert a book on your Mac and transfer it over Wi-Fi. |

## Submit a change

Keep `main` as the only permanent branch. Use a temporary branch for each pull request.
Submitting a branch requires only `git` and GitHub CLI (`gh`). Isolated Docker end-to-end tests and the cold `omp` review run on the Hetzner VPS so reviews continue without a laptop.

Install this alias once per clone. It runs the submitter from `origin/main` with isolated Python imports.
Do not run the proposed branch's copy of the submitter.

```sh
git config --local alias.submit '!git fetch origin main && git show origin/main:scripts/submit.py | python3 -I -'
```

The Hetzner review host keeps the dedicated SSH signing key in `.git/cold-review`. GitHub stores only the public key.
For a new installation or key rotation on the VPS, run the next commands once. Rotation invalidates receipts from the previous key.

```sh
ssh-keygen -t ed25519 -f .git/cold-review -N '' -C kindle-vps
gh variable set COLD_REVIEW_PUBLIC_KEY < .git/cold-review.pub
```

1. Start a branch with `git fetch origin && git switch -c change/topic origin/main`.
2. Commit the change. Keep the working tree clean.
3. Run `git submit` to validate, push the branch and open the pull request.
4. Wait for `Suite E2E` (cached GitHub Actions Docker E2E) and `Cold review` (VPS worker) on the pull request.
5. If the reviewer requests changes, the combined VPS PR worker (`scripts/revision_worker.py`, via `kindle-suite-pr.timer`) automatically attempts up to 2 bounded tool-less revisions, validates and commits the resulting text edits in a detached worktree (only for non-trusted paths), and verifies them with offline Docker E2E before pushing so `Suite E2E` and the cold reviewer re-evaluate the updated commit.
   If the PR touches trusted/workflow files or remains blocked after the retry limit, the worker escalates to `@0xf3dz` on the PR and stops until the owner decides whether to revise or close.
6. Merge only after both checks pass. GitHub deletes the temporary branch.

On rejection, the GitHub review tags the repository owner. GitHub notification preferences control email delivery.
If the owner requests a correction, commit the fix and run `git submit` again.
The owner's decision does not replace the required cold approval.

A single combined VPS service (`kindle-suite-pr.timer` / `kindle-suite-pr.service`) checks for open PRs targeting `main` using a conditional ETag poll (zero `git fetch` when idle).
When open PRs exist, it fetches `origin/main` once and runs `scripts/review_worker.py` followed by `scripts/revision_worker.py` from `origin/main` with isolated Python imports.
For each unreviewed revision, `scripts/review_worker.py` waits for GitHub Actions `Suite E2E` to complete on that exact commit (avoiding duplicate E2E runs), rejects immediately if `Suite E2E` failed, and otherwise invokes a fresh tool-less cold reviewer with the diff and proposed files before signing and dispatching `review.yml`.
For trusted work on macOS, `make check` also tests the installed Chrome browser and pinned calibre version.
The manual live-feed workflow remains separate.

The reviewer receives the text diff and proposed text files in a fresh session without tools, shell access, server credentials or author history. It cannot inspect binary patches.
The publisher on `main` verifies the signed decision against the repository, pull request and both commits.
Only one verdict applies per PR revision. A failed reviewer or missing receipt blocks the merge.
In **Settings → Actions → General**, enable **Allow GitHub Actions to create and approve pull requests**.
The organization policy must permit this setting. Use read-only default workflow permissions.
Require pull requests and strict updates on `main`. Require both checks from GitHub Actions.
Require one native approval and dismiss stale approvals. Check that the bot approval counts before the first protected merge.

If the publisher fails after a review, retry the original dispatch instead of `git submit`.
This preserves its signed verdict. The publisher can repair a missing status without a second review.

```sh
gh run list --workflow review.yml --status failure
gh run rerun RUN_ID --failed
gh run watch RUN_ID --exit-status
```

The owner must inspect changes to these files before clearance:
- `.github/workflows/`
- `scripts/submit.py`, `scripts/publish.py`, `scripts/review_worker.py`, `scripts/revision_worker.py` and `scripts/brief_healer.py`
- `scripts/checks.Dockerfile`
- `kindle-brief/pyproject.toml` and `kindle-brief/uv.lock`
Only the owner may grant clearance with `git config --local suite.workflowClearance "$(git rev-parse HEAD)"`.
The key on the VPS protects review signing from branch code in Docker and from author sessions.

## Book glossary

Use Python 3.11 or later and KOReader v2026.07.1. Configure the `kindle` SSH alias for your Kindle.
The device needs `tar` and `sha256sum`. Use `--host ALIAS` for another SSH alias.

### Send a book

Use only books that you can share with the model provider. This command sends the book text in batches
to Muse Glimmer 1.5 through `omp` on your computer. Check the provider terms and account limits first.
The converter and Kindle Brief do not use this service.

1. Install `omp` and use `/login stencil`.
2. Close KOReader and install the plugin once: `python3 -m glossary install`.
3. Send each book with `python3 -m glossary send "/path/to/book.epub"`.
4. Open the EPUB in KOReader. Press and hold a term to see its definition.
5. Use the native Vocabulary Builder controls to save the word for review.

`send` prepares both files before transfer. It puts the EPUB and `book.epub.glossary.json` in `/mnt/us/books/`.
It refuses a different edition with the same filename. Keep the two files together. If you rename the book,
rename the glossary too. A direct `scp` transfer does not create a glossary.

Use `python3 -m glossary build "/path/to/book.epub"` for a local preview. The command prints the JSON path.
You can correct definitions there before `send`. The suite reuses the glossary for identical EPUB bytes.
Keep `output/glossaries/` private. It contains definitions and cached model replies with short excerpts.
To regenerate a book, remove its generated JSON. Remove `output/glossaries/batches/` to discard the shared batch cache.

The generator selects up to 768 terms from the EPUB in chapter order. It checks literal spellings and evidence
from the first occurrence. The model can miss terms or make errors. The context limit reduces spoiler risk
but cannot exclude spoilers. A failed build stops delivery. Repeat the command to reuse validated batches.

### Enable new definitions over Wi-Fi

The offline glossary works without a server. For an unknown term, the plugin shows exact dictionary matches
and queues the term with up to 1,500 bytes of local context. If you configure a server, the plugin sends
these requests when the book opens or the network returns. The server passes the title, author, term and
context to Glimmer. Use **Retry queued glossary lookups** for a manual attempt.

1. On your private server, install the suite and `omp`. Sign in to Stencil as the service user.
2. Generate a separate token with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`.
3. Set `GLOSSARY_TOKEN` in the private environment of the server and the Mac. Keep it out of Git.
4. Run the service as an unprivileged user. Use a private, persistent directory for the database:

   ```sh
   python3 -m glossary serve --database "$HOME/book-definitions.sqlite3"
   ```

5. Configure your HTTPS reverse proxy to forward only `POST /define` to `http://127.0.0.1:8791/define`.
   Use a public trusted certificate and a timeout above 25 seconds. Restrict access to your device if possible.
6. Close KOReader. Run `python3 -m glossary install --url https://YOUR-HOST/define` on the Mac.
   The plugin stores this token in `koreader/settings/book_glossary.json` on the Kindle. Protect access to the device.
   A later install without `--url` preserves the configuration. Remove the JSON file to turn off live requests.

The Kindle saves successful answers in `koreader/settings/book_glossary.sqlite3`. The server keeps a second
copy. The same term in the same edition needs no new request, even after a restart. The glossary preserves
case and recognises explicit aliases. Select **Redefine in context** to replace a definition for this book.
A failed request leaves the previous definition intact. Pending excerpts stay on the Kindle until success.

## Kindle Brief

Install [uv](https://docs.astral.sh/uv/) and use Python 3.11 or later. Start in the repository root.

```sh
cd kindle-brief
uv run --locked kindle-brief build --dry-run
```

Open the EPUB in `out/` or select it in the converter. A dry run does not send email or change `state.json`.

Edit `sources.yaml` to select feeds, article limits and a time zone. The sample uses Queensland weather and surf forecasts.
The brief uses publisher text without AI summaries. A feed can provide only a headline and a short description.

### Optional email delivery

1. Add your sender address to the approved list for Send to Kindle in your Amazon account.
2. Copy `.env.example` to `.env` and set the mail server and addresses. Use port 465 for implicit TLS or 587 for STARTTLS.
3. Run `uv run --locked kindle-brief run` to build and send the issue.

The `run` command records article URLs after the mail server accepts the message. The `build` command also records URLs unless you specify `--dry-run`.
Use `uv run --locked kindle-brief send out/FILE.epub` to send an existing issue without a new build.

For daily delivery, schedule `run` from `kindle-brief/` on the VPS with `--env-file`, `--state`, and `--health-out` stored outside Git (for example in `~/.config/kindle-brief/`).
The VPS healer worker (`scripts/brief_healer.py`, via `kindle-suite-heal.timer`) monitors `health.json` with zero LLM usage on healthy runs; when a feed, weather/surf source, or build step fails persistently, it proposes a tool-less fix inside `kindle-brief/`, verifies offline Docker E2E and offline replay (`--network=none`) of trusted public-IP fetches, and opens a pull request into the normal cold-review CI pipeline (SMTP delivery errors alert the owner with allowlisted error classes only, without editing code).
The manual GitHub Actions check tests a build without email or publication of the EPUB.

## EPUB to AZW3

Convert EPUB files to AZW3 on your Mac. The application keeps book files on your local network.
The application pins calibre 8.5.0 and uses its default conversion settings.

<p align="center">
  <img src="assets/imports-2.png" width="49%" alt="Command selection screen">
  <img src="assets/imports-1.webp" width="49%" alt="Kindle download commands">
</p>

### Requirements

- macOS
- Python 3
- An internet connection for the first setup only
- A Kindle and Mac on the same Wi-Fi network

### Set up the converter

Run the setup once:

```sh
cd ~/dev/kindle-suite
./setup
```

The setup downloads calibre 8.5.0 from the official calibre archive. It installs the application in the ignored `.tools` directory.

### Convert and transfer a book

1. Start the application:

   ```sh
   cd ~/dev/kindle-suite
   ./run
   ```

2. Use the Up Arrow and Down Arrow keys to move the `>` cursor.
3. Select `import .epub` and press Enter.
4. Select an EPUB file and wait for the conversion.
5. Open the displayed address in the Kindle web browser.
6. Select `view imports` to see prior conversions.
7. Stop the application with Control-C after the download.

The application stores generated files in the ignored `output` directory. It listens on port `8787` and serves only generated AZW3 files.

### Options

Use another port:

```sh
./run --port 9000
```

Do not open the Mac browser:

```sh
./run --no-open
```

Bind the application only to the Mac when Kindle access is not required:

```sh
./run --host 127.0.0.1
```

### Conversion engine

The application runs this conversion without extra options:

```sh
ebook-convert input.epub output.azw3
```

The calibre binary stays outside Git. calibre uses the GNU General Public License version 3.
