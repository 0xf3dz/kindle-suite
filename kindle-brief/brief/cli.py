from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import stat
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


def _stat_id(path: Path | None, *, follow: bool = True) -> tuple[int, int] | None:
    if path is None:
        return None
    try:
        st = os.stat(path) if follow else os.lstat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _ancestor_identity_tail(path: Path) -> tuple[tuple[int, int], tuple[str, ...]] | None:
    cur = path
    tail: list[str] = []
    while True:
        ident = _stat_id(cur, follow=True)
        if ident is not None:
            return ident, tuple(reversed(tail))
        parent = cur.parent
        if parent == cur:
            return None
        tail.append(cur.name)
        cur = parent


def _same_or_nested_alias(path_a: Path, path_b: Path) -> bool:
    anc_a = _ancestor_identity_tail(path_a)
    anc_b = _ancestor_identity_tail(path_b)
    if anc_a is None or anc_b is None or anc_a[0] != anc_b[0]:
        return False
    ta = tuple(part.casefold() for part in anc_a[1])
    tb = tuple(part.casefold() for part in anc_b[1])
    return ta[:len(tb)] == tb or tb[:len(ta)] == ta


def _open_pinned_parent_dir(resolved_target: Path) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.open(resolved_target.anchor or "/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in resolved_target.parent.parts[1:]:
            try:
                next_fd = os.open(part, flags, dir_fd=cur_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o755, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(part, flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
    except BaseException:
        os.close(cur_fd)
        raise
    return cur_fd


def _assert_regular_or_missing_leaf(
    dir_fd: int,
    leaf_name: str,
    original: Path,
    protected_ids: set[tuple[int, int]] | None = None,
) -> None:
    try:
        st = os.lstat(leaf_name, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"--health-out must be a regular file or missing path: {original}")
    if protected_ids and (st.st_dev, st.st_ino) in protected_ids:
        raise ValueError(f"--health-out aliases a protected target path: {original}")


_ISSUE_NAME_RE = re.compile(r"^Daily-Brief-\d{4}-\d{2}-\d{2}\.epub$")


def _prune_old_issues(out_dir: Path, keep: int, preserve: Path | None = None) -> None:
    if keep <= 0 or not out_dir.is_dir():
        return
    issues: list[Path] = []
    for entry in out_dir.iterdir():
        if not _ISSUE_NAME_RE.fullmatch(entry.name):
            continue
        try:
            st = os.lstat(entry)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            issues.append(entry)
    issues.sort(key=lambda p: p.name, reverse=True)
    preserve_name = preserve.name if preserve is not None else ""
    for stale in issues[keep:]:
        if stale.name == preserve_name:
            continue
        try:
            stale.unlink()
        except OSError:
            pass


def _collect_protected_ids(
    protected_paths: list[Path | None], *, reserve_out_dir: Path | None = None
) -> set[tuple[int, int]]:
    ids: set[tuple[int, int]] = set()
    extras: list[Path] = []
    if reserve_out_dir is not None:
        out_res = reserve_out_dir.resolve()
        if out_res.is_dir():
            extras.extend(out_res.glob("*.epub"))
    for path in [p for p in protected_paths if p is not None] + extras:
        for follow in (False, True):
            ident = _stat_id(path, follow=follow)
            if ident is not None:
                ids.add(ident)
    return ids


def _reserve_health_temp(dir_fd: int) -> tuple[int, str]:
    tmp_name = f".health-{os.getpid()}-{secrets.token_hex(8)}.tmp"
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp_fd = os.open(tmp_name, open_flags, 0o600, dir_fd=dir_fd)
    return tmp_fd, tmp_name


def _write_health_report_fd(
    dir_fd: int | None,
    leaf_name: str,
    report: dict,
    *,
    reserved: tuple[int, str] | None = None,
    protected_ids: set[tuple[int, int]] | None = None,
) -> None:
    if dir_fd is None:
        return
    if reserved is not None:
        tmp_fd, tmp_name = reserved
    else:
        tmp_fd, tmp_name = _reserve_health_temp(dir_fd)
    fd_open = True
    try:
        if protected_ids:
            try:
                st = os.lstat(leaf_name, dir_fd=dir_fd)
            except FileNotFoundError:
                st = None
            if st is not None and stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) in protected_ids:
                raise ValueError(f"--health-out aliases a protected target path: {leaf_name}")
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            fd_open = False
            json.dump(report, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, leaf_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        if fd_open:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def _dedupe_failures(diagnostics: list[dict[str, object]]) -> list[dict[str, object]]:
    seen: set[str] = set()
    deduped: list[dict[str, object]] = []
    for item in diagnostics:
        key = str(item.get("key", ""))
        if key and key not in seen:
            seen.add(key)
            deduped.append(item)
    return deduped


def _ensure_distinct_health_path(
    health_out: Path | None,
    protected_paths: list[Path | None],
    *,
    reserve_out_dir: Path | None = None,
) -> Path | None:
    if health_out is None:
        return None
    if ".." in health_out.parts:
        raise ValueError(f"--health-out must not contain '..' components: {health_out}")
    if health_out.is_symlink():
        raise ValueError(f"--health-out must not be a symlink: {health_out}")
    abs_health = Path(os.path.abspath(health_out))
    resolved_health = health_out.resolve()
    health_variants = (abs_health, resolved_health)
    if any(p.suffix.lower() == ".epub" for p in health_variants):
        raise ValueError(f"--health-out must not target an EPUB file: {health_out}")
    extra_protected: list[Path] = []
    if reserve_out_dir is not None:
        extra_protected.append(reserve_out_dir)
        out_res = reserve_out_dir.resolve()
        if out_res.is_dir():
            for existing_epub in out_res.glob("*.epub"):
                extra_protected.append(existing_epub)
    all_protected = [p for p in protected_paths if p is not None] + extra_protected
    for other in all_protected:
        for other_var in (Path(os.path.abspath(other)), other.resolve()):
            for h_var in health_variants:
                if (
                    h_var == other_var
                    or other_var in h_var.parents
                    or h_var in other_var.parents
                    or _same_or_nested_alias(h_var, other_var)
                ):
                    raise ValueError(f"--health-out conflicts with existing target path: {other}")
    return resolved_health


def _run_build(
    *,
    config_path: Path,
    state_path: Path,
    output_path: Path | None,
    out_dir: Path = Path("out"),
    keep_issues: int = 0,
    ignore_state: bool,
    save_state: bool,
    send: bool,
    health_out: Path | None = None,
    env_path: Path | None = None,
) -> int:
    if keep_issues < 0:
        raise ValueError("--keep-issues must be non-negative")
    reserve_dir = out_dir if output_path is None else None
    protected_base = [config_path, state_path, env_path, output_path]
    write_health = _ensure_distinct_health_path(
        health_out,
        protected_base,
        reserve_out_dir=reserve_dir,
    )
    health_dir_fd = _open_pinned_parent_dir(write_health) if write_health is not None else None
    health_leaf = write_health.name if write_health is not None else ""
    reserved_tmp: tuple[int, str] | None = None
    if health_dir_fd is not None and health_out is not None:
        try:
            if reserve_dir is not None:
                out_id = _stat_id(reserve_dir, follow=True)
                dir_st = os.fstat(health_dir_fd)
                if out_id is not None and (dir_st.st_dev, dir_st.st_ino) == out_id:
                    raise ValueError(f"--health-out must not write inside output directory: {health_out}")
            protected_ids = _collect_protected_ids(protected_base, reserve_out_dir=reserve_dir)
            _assert_regular_or_missing_leaf(health_dir_fd, health_leaf, health_out, protected_ids)
            reserved_tmp = _reserve_health_temp(health_dir_fd)
        except BaseException:
            os.close(health_dir_fd)
            raise
    target_path: Path | None = output_path
    had_error = False
    now_utc = datetime.now(tz=timezone.utc)
    diagnostics: list[dict[str, object]] = []
    feed_stats: dict[str, dict[str, object]] = {}
    report: dict = {
        "timestamp": now_utc.isoformat(),
        "ok": False,
        "dry_run": not send and not save_state,
        "total_items": 0,
        "total_words": 0,
        "weather_enabled": False,
        "weather_ok": False,
        "weather_source": None,
        "surf_enabled": False,
        "surf_ok": False,
        "surf_spots": 0,
        "sections": {},
        "feeds": {},
        "failures": [],
        "fatal_error": None,
    }
    stage = "build"
    try:
        if env_path is not None:
            load_dotenv_if_present(env_path)
        brief_cfg = load_config(config_path)
        target_path = output_path or _default_output_path(
            brief_cfg.timezone, out_dir, now_utc
        )
        try:
            _ensure_distinct_health_path(health_out, [target_path])
        except ValueError:
            write_health = None
            raise
        report["weather_enabled"] = bool(brief_cfg.weather.enabled)
        report["surf_enabled"] = bool(brief_cfg.surf.enabled)
        state = StateStore(state_path)
        seen_urls = set() if ignore_state else state.seen_urls()

        with httpx.Client(
            headers={"User-Agent": USER_AGENT},
            timeout=httpx.Timeout(20.0, connect=10.0),
        ) as client:
            weather = fetch_weather(client, brief_cfg.weather, diagnostics=diagnostics)
            surf = fetch_surf(client, brief_cfg.surf, diagnostics=diagnostics)
            raw_by_section = [
                (
                    section,
                    fetch_section_items(
                        client,
                        brief_cfg,
                        section,
                        now_utc,
                        seen_urls,
                        diagnostics=diagnostics,
                        feed_stats=feed_stats,
                    ),
                )
                for section in brief_cfg.sections
            ]

        report["weather_ok"] = weather is not None
        report["weather_source"] = weather.source_label if weather else None
        report["surf_spots"] = len(surf)
        report["surf_ok"] = (
            bool(surf)
            and len(surf) == len(brief_cfg.surf.spots)
            and all((s.wave_height_m is not None or s.swell_height_m is not None) for s in surf)
        )
        report["feeds"] = feed_stats
        sections = organize_sections(brief_cfg, raw_by_section)
        report["sections"] = {sec.config.id: len(sec.items) for sec in sections}
        if not sections:
            print("No new items found; skipping EPUB build.")
            report["ok"] = True
            return 0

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
        report["total_items"] = total_items
        report["total_words"] = total_words
        print(
            f"Built {target_path} (issue #{issue_number}, {total_items} items, {total_words} words)"
        )
        for sec in sections:
            print(f"  - {sec.config.title}: {len(sec.items)} items, {sec.word_count} words")

        if send:
            stage = "delivery"
            send_epub_to_kindle(target_path)
            print(f"Sent {target_path.name} via SMTP.")

        if save_state:
            stage = "build"
            urls = [item.canonical_url for sec in sections for item in sec.items]
            state.record_issue(urls, now_utc)
            state.save()
            print(f"Updated {state_path} ({len(state.seen)} tracked URLs).")
            if keep_issues > 0 and output_path is None:
                _prune_old_issues(out_dir, keep_issues, preserve=target_path)

        report["ok"] = True
        return 0
    except Exception as exc:
        code = getattr(exc, "smtp_code", None)
        if code is None and isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
            code = int(exc.response.status_code)
        fatal: dict[str, object] = {
            "key": "delivery:smtp" if stage == "delivery" else "build:fatal",
            "kind": "delivery" if stage == "delivery" else "build",
            "source": "smtp" if stage == "delivery" else "kindle-brief",
            "error_class": type(exc).__name__,
        }
        if isinstance(code, int):
            fatal["status_code"] = code
        report["fatal_error"] = fatal
        had_error = True
        raise
    except BaseException:
        had_error = True
        raise
    finally:
        try:
            if write_health is not None and health_dir_fd is not None:
                report["feeds"] = feed_stats
                report["failures"] = _dedupe_failures(diagnostics)
                final_ids = _collect_protected_ids(
                    [*protected_base, target_path], reserve_out_dir=reserve_dir
                )
                try:
                    _write_health_report_fd(
                        health_dir_fd, health_leaf, report,
                        reserved=reserved_tmp, protected_ids=final_ids,
                    )
                    reserved_tmp = None
                except Exception as write_exc:
                    reserved_tmp = None
                    if had_error:
                        print(f"Warning: failed to write health report: {type(write_exc).__name__}", file=sys.stderr)
                    else:
                        raise
        finally:
            if reserved_tmp is not None and health_dir_fd is not None:
                try:
                    os.close(reserved_tmp[0])
                except OSError:
                    pass
                try:
                    os.unlink(reserved_tmp[1], dir_fd=health_dir_fd)
                except OSError:
                    pass
            if health_dir_fd is not None:
                os.close(health_dir_fd)


def main(argv: list[str] | None = None) -> int:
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
        p.add_argument("--env-file", type=Path, default=Path(".env"))
        p.add_argument("--out", type=Path, default=None)
        p.add_argument("--out-dir", type=Path, default=Path("out"))
        p.add_argument(
            "--keep-issues",
            type=int,
            default=0,
            help="Keep only the newest N Daily-Brief-*.epub files in --out-dir (0 keeps all)",
        )
        p.add_argument("--health-out", type=Path, default=None)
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
    p_send.add_argument("--env-file", type=Path, default=Path(".env"))
    p_send.add_argument("epub_path", type=Path)

    args = parser.parse_args(argv)

    if args.command == "send":
        load_dotenv_if_present(args.env_file)
        send_epub_to_kindle(args.epub_path)
        print(f"Sent {args.epub_path.name} via SMTP.")
        return 0

    if args.command == "build":
        return _run_build(
            config_path=args.config,
            state_path=args.state,
            output_path=args.out,
            out_dir=args.out_dir,
            keep_issues=args.keep_issues,
            ignore_state=args.ignore_state,
            save_state=not args.dry_run,
            send=False,
            health_out=args.health_out,
            env_path=args.env_file,
        )

    if args.command == "run":
        return _run_build(
            config_path=args.config,
            state_path=args.state,
            output_path=args.out,
            out_dir=args.out_dir,
            keep_issues=args.keep_issues,
            ignore_state=args.ignore_state,
            save_state=not args.dry_run,
            send=not args.dry_run,
            health_out=args.health_out,
            env_path=args.env_file,
        )

    return 1


if __name__ == "__main__":
    sys.exit(main())
