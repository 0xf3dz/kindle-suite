from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from brief.config import load_config
from brief.deliver import load_dotenv_if_present, send_epub_to_kindle
from brief.epub_builder import build_epub
from brief.fetch import USER_AGENT, fetch_section_items, fetch_surf, fetch_weather
from brief.organize import StateStore, organize_sections


def _default_output_path(tz_name: str, out_dir: Path, now_utc: datetime) -> Path:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("UTC")
    iso_date = now_utc.astimezone(tz).strftime("%Y-%m-%d")
    return out_dir / f"Daily-Brief-{iso_date}.epub"


def _run_build(
    *,
    config_path: Path,
    state_path: Path,
    output_path: Path | None,
    ignore_state: bool,
    save_state: bool,
    send: bool,
) -> int:
    brief_cfg = load_config(config_path)
    state = StateStore(state_path)
    seen_urls = set() if ignore_state else state.seen_urls()
    now_utc = datetime.now(tz=timezone.utc)

    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(20.0, connect=10.0),
    ) as client:
        weather = fetch_weather(client, brief_cfg.weather)
        surf = fetch_surf(client, brief_cfg.surf)
        raw_by_section = [
            (
                section,
                fetch_section_items(client, brief_cfg, section, now_utc, seen_urls),
            )
            for section in brief_cfg.sections
        ]

    sections = organize_sections(brief_cfg, raw_by_section)
    if not sections:
        print("No new items found; skipping EPUB build.")
        return 0

    target_path = output_path or _default_output_path(
        brief_cfg.timezone, Path("out"), now_utc
    )
    issue_number = state.next_issue_number()

    build_epub(
        brief_cfg=brief_cfg,
        issue_number=issue_number,
        now_utc=now_utc,
        weather=weather,
        surf=surf,
        sections=sections,
        output_path=target_path,
    )

    total_items = sum(len(s.items) for s in sections)
    total_words = sum(s.word_count for s in sections)
    print(f"Built {target_path} (issue #{issue_number}, {total_items} items, {total_words} words)")
    for sec in sections:
        print(f"  - {sec.config.title}: {len(sec.items)} items, {sec.word_count} words")

    if send:
        send_epub_to_kindle(target_path)
        print(f"Sent {target_path.name} via SMTP.")

    if save_state:
        urls = [item.canonical_url for sec in sections for item in sec.items]
        state.record_issue(urls, now_utc)
        state.save()
        print(f"Updated {state_path} ({len(state.seen)} tracked URLs).")

    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv_if_present(Path(".env"))

    parser = argparse.ArgumentParser(
        prog="kindle-brief",
        description="Deterministic daily news brief generator for Kindle EPUB",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name, help_text in [
        ("build", "Fetch feeds and build a local EPUB without sending email"),
        ("run", "Fetch feeds, build EPUB, send to Kindle, and update state.json"),
    ]:
        p = sub.add_parser(cmd_name, help=help_text)
        p.add_argument("--config", type=Path, default=Path("sources.yaml"))
        p.add_argument("--state", type=Path, default=Path("state.json"))
        p.add_argument("--out", type=Path, default=None)
        p.add_argument(
            "--ignore-state",
            action="store_true",
            help="Ignore previously seen URLs in state.json",
        )
        p.add_argument(
            "--dry-run",
            action="store_true",
            help="Build EPUB without sending email or updating state.json",
        )

    p_send = sub.add_parser("send", help="Send an existing EPUB file to Kindle via SMTP")
    p_send.add_argument("epub_path", type=Path)

    args = parser.parse_args(argv)

    if args.command == "send":
        send_epub_to_kindle(args.epub_path)
        print(f"Sent {args.epub_path.name} via SMTP.")
        return 0

    if args.command == "build":
        return _run_build(
            config_path=args.config,
            state_path=args.state,
            output_path=args.out,
            ignore_state=args.ignore_state,
            save_state=not args.dry_run,
            send=False,
        )

    if args.command == "run":
        return _run_build(
            config_path=args.config,
            state_path=args.state,
            output_path=args.out,
            ignore_state=args.ignore_state,
            save_state=not args.dry_run,
            send=not args.dry_run,
        )

    return 1


if __name__ == "__main__":
    sys.exit(main())
