# Kindle Suite

| Tool | Location | Purpose |
| --- | --- | --- |
| [Kindle Brief](#kindle-brief) | `kindle-brief/` | Build a newspaper-style EPUB from news feeds and forecasts. |
| [EPUB to AZW3](#epub-to-azw3) | Repository root | Convert a book on your Mac and transfer it over Wi-Fi. |

## Submit a change

Keep `main` as the only permanent branch. Use a temporary branch for each pull request.
The local submission command requires GitHub CLI, Docker and an authenticated `omp` installation on the maintainer's Mac.

Install this alias once per clone. It runs the submitter from `origin/main` with isolated Python imports.
Do not run the proposed branch's copy of the submitter.

```sh
git config --local alias.submit '!git fetch origin main && git show origin/main:scripts/submit.py | python3 -I -'
```

The maintainer keeps a dedicated SSH signing key in `.git/cold-review`. GitHub stores only the public key.
For a new installation or key rotation, run the next commands once. Rotation invalidates receipts from the previous key.

```sh
ssh-keygen -t ed25519 -f .git/cold-review -N '' -C kindle-suite-cold-review
gh variable set COLD_REVIEW_PUBLIC_KEY < .git/cold-review.pub
```

1. Start a branch with `git fetch origin && git switch -c change/topic origin/main`.
2. Commit the change. Keep the working tree clean.
3. Run `git submit`. Docker tests the committed files without the host checkout or credentials.
4. Wait for `Suite E2E` and `Cold review` on the pull request.
5. If the reviewer requests changes, stop. Send the owner the pull request link and the reason in chat.
   Wait for the owner's decision before you edit, resubmit or close the pull request.
6. Merge only after both checks pass. GitHub deletes the temporary branch.

On rejection, the GitHub review tags the repository owner. GitHub notification preferences control email delivery.
If the owner requests a correction, commit the fix and run `git submit` again.
The owner's decision does not replace the required cold approval.

The first Docker build installs Chromium and calibre. The tests use local news and mail servers without external network access.
The local build uses the Dockerfile and dependencies from `main` unless the owner clears the exact revision below.
For trusted work on macOS, `make check` also tests the installed Chrome browser and pinned calibre version.
The manual live-feed workflow remains separate.

The reviewer receives the text diff in a fresh session without tools or author history. It cannot inspect binary patches.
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
- `scripts/submit.py` and `scripts/publish.py`
- `scripts/checks.Dockerfile`
- `kindle-brief/pyproject.toml` and `kindle-brief/uv.lock`
Only the owner may grant clearance with `git config --local suite.workflowClearance "$(git rev-parse HEAD)"`.
The key protects the submission process from branch code in Docker. The owner of this Mac and repository remains trusted.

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

For daily delivery, schedule `run` from the `kindle-brief/` directory on one host. Keep `.env` and `state.json` on that host.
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
