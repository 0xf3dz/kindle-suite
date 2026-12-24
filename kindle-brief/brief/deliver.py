from __future__ import annotations

import os
import smtplib
from email.message import EmailMessage
from pathlib import Path


def load_dotenv_if_present(dotenv_path: Path) -> None:
    if not dotenv_path.exists():
        return
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def send_epub_to_kindle(epub_path: Path) -> None:
    if not epub_path.exists():
        raise FileNotFoundError(f"EPUB not found: {epub_path}")

    smtp_host = os.environ.get("SMTP_HOST", "127.0.0.1").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "25").strip())
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_password = os.environ.get("SMTP_PASSWORD", "").strip()
    smtp_from = os.environ.get("SMTP_FROM", smtp_user).strip()
    kindle_email = os.environ.get("KINDLE_EMAIL", "").strip()

    is_local_relay = smtp_host in {"127.0.0.1", "localhost", "::1"} and not smtp_password

    required = [("SMTP_FROM", smtp_from), ("KINDLE_EMAIL", kindle_email)]
    if not is_local_relay:
        required.extend([("SMTP_USER", smtp_user), ("SMTP_PASSWORD", smtp_password)])

    missing = [name for name, val in required if not val]
    if missing:
        raise RuntimeError(
            f"Missing required SMTP environment variables: {', '.join(missing)}"
        )

    msg = EmailMessage()
    msg["From"] = smtp_from
    msg["To"] = kindle_email
    msg["Subject"] = epub_path.stem
    msg.set_content("Daily Brief EPUB attached.")
    msg.add_attachment(
        epub_path.read_bytes(),
        maintype="application",
        subtype="epub+zip",
        filename=epub_path.name,
    )

    if smtp_port == 465:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30) as server:
            server.login(smtp_user, smtp_password)
            server.send_message(msg)
    elif is_local_relay:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
            server.ehlo()
            server.send_message(msg)
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(smtp_user, smtp_password)
            server.send_message(msg)
