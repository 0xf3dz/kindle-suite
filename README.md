# Kindle Suite

| Tool | Location | Purpose |
| --- | --- | --- |
| [Kindle Brief](#kindle-brief) | `kindle-brief/` | Build a newspaper-style EPUB from news feeds and forecasts. |
| [EPUB to AZW3](#epub-to-azw3) | Repository root | Convert a book on your Mac and transfer it over Wi-Fi. |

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
