import asyncio
import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from email import message_from_bytes, policy
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

import yaml
from aiosmtpd.smtp import SMTP
from playwright.sync_api import sync_playwright

import app
from brief.config import load_config

ROOT = Path(__file__).resolve().parents[1]


class Feed(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'application/rss+xml')
        self.end_headers()
        if self.path == '/empty':
            return
        if self.path == '/non-feed':
            self.wfile.write(b'<root><status>ok</status></root>')
            return
        if self.path == '/quiet-rss':
            self.wfile.write(b'<rss version="2.0"><channel><title>Quiet</title></channel></rss>')
            return
        published = formatdate(usegmt=True)
        self.wfile.write(f'''<rss version="2.0"><channel><title>Local news</title>
          <item><title>Storms off the coast</title><link>https://example.org/storm</link>
          <pubDate>{published}</pubDate>
          <description>Strong winds. Get our breaking news email , free app or daily news podcast</description></item>
          <item><title>Same report</title><link>https://example.org/storm?utm_source=test</link>
          <pubDate>{published}</pubDate></item>
        </channel></rss>'''.encode())


@contextmanager
def serve(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            thread.join()


class Inbox:
    def __init__(self):
        self.messages = []

    async def handle_DATA(self, server, session, envelope):
        self.messages.append(message_from_bytes(envelope.content, policy=policy.default))
        return '250 OK'


class Suite(unittest.TestCase):
    def test_publication_config(self):
        cfg = load_config(ROOT / 'kindle-brief/sources.yaml')
        ids = [section.id for section in cfg.sections]
        self.assertTrue(ids)
        self.assertEqual(len(set(ids)), len(ids))
        for section in cfg.sections:
            self.assertTrue(section.feeds)
            self.assertGreater(section.max_items, 0)

    def test_unnamed_feed_extraction_report_omits_article_credentials(self):
        import httpx

        from brief.cli import _open_pinned_parent_dir, _write_health_report_fd
        from brief.fetch import _extract_web_article

        url = 'https://privateuser:privatepass@example.org/article'
        transport = httpx.MockTransport(lambda request: httpx.Response(200, text='<p>Article</p>'))
        with tempfile.TemporaryDirectory() as tmp, httpx.Client(transport=transport) as client:
            health_path = (Path(tmp) / 'health.json').resolve()
            for error, expected in [(None, 'EmptyExtractionError'), (ValueError(url), 'ValueError')]:
                with self.subTest(error_class=expected):
                    diagnostics = []
                    with patch('brief.fetch.trafilatura.extract', return_value=None, side_effect=error):
                        _extract_web_article(
                            client, url, source='', section='local', diagnostics=diagnostics,
                        )
                    fd = _open_pinned_parent_dir(health_path)
                    try:
                        _write_health_report_fd(fd, health_path.name, {'failures': diagnostics})
                    finally:
                        os.close(fd)
                    raw_health = health_path.read_text()
                    self.assertNotIn('privateuser', raw_health)
                    self.assertNotIn('privatepass', raw_health)
                    failure, = json.loads(raw_health)['failures']
                    self.assertEqual(failure['error_class'], expected)
                    self.assertEqual(failure['source'], 'example.org')
                    self.assertEqual(failure['key'], 'extract:local:example.org')

    def test_health_report_rejects_missing_state_path_nesting(self):
        for state, health, expected in [
            ('state.json', 'state.json/health.json', '--health-out conflicts'),
            ('state.json', 'STATE.JSON', '--health-out conflicts'),
            ('state.json', 'STATE.JSON/health.json', '--health-out conflicts'),
            ('history/state.json', 'history', '--health-out conflicts'),
            ('state.json', 'state.json/../health.json', ".."),
        ]:
            with self.subTest(state=state, health=health), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                command = ['kindle-brief', 'build', '--dry-run', '--health-out', health]
                if state != 'state.json':
                    command.extend(['--state', state])
                result = subprocess.run(
                    command, cwd=folder, capture_output=True, text=True, timeout=30,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertFalse((folder / state).exists())
                self.assertFalse((folder / health).exists())
                self.assertFalse((folder / 'health.json').exists())
        # Dangling default out/ symlink ancestor (--health-out data when out -> data/books) must leave data absent.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'sources.yaml').write_text('sections: [invalid: yaml: :\n')
            (folder / 'out').symlink_to('data/books')
            res = subprocess.run(
                ['kindle-brief', 'build', '--dry-run', '--health-out', 'data'],
                cwd=folder, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn('--health-out conflicts', res.stderr)
            self.assertFalse((folder / 'data').exists())
        # Missing-state bind-mount alias (distinct paths sharing directory inode) must be rejected before mkdir/write.
        from brief.cli import _run_build, _stat_id
        with tempfile.TemporaryDirectory() as tmp:
            mount_a = (Path(tmp) / 'mount_a').resolve()
            mount_b = (Path(tmp) / 'mount_b').resolve()
            mount_a.mkdir()
            mount_b.mkdir()
            shared_id = _stat_id(mount_a)
            real_stat = _stat_id

            def aliased_stat(p, *, follow=True):
                if p is not None and Path(p).resolve() == mount_b:
                    return shared_id
                return real_stat(p, follow=follow)

            with patch('brief.cli._stat_id', side_effect=aliased_stat):
                for bad_health in (mount_b / 'state.json', mount_b / 'state.json' / 'health.json'):
                    with self.assertRaisesRegex(ValueError, '--health-out conflicts'):
                        _run_build(
                            config_path=mount_a / 'sources.yaml', state_path=mount_a / 'state.json',
                            output_path=mount_a / 'o.epub', ignore_state=True, save_state=False, send=False,
                            health_out=bad_health,
                        )
            self.assertFalse((mount_a / 'state.json').exists())
            self.assertFalse((mount_b / 'state.json').exists())

    def test_fetch_section_items_feed_stats_without_diagnostics(self):
        from datetime import datetime, timezone

        import httpx
        from brief.config import BriefConfig, FeedConfig, SectionConfig
        from brief.fetch import fetch_section_items

        def handler(request):
            if request.url.path == '/fail':
                return httpx.Response(500, text='boom')
            return httpx.Response(200, text='<rss version="2.0"><channel><title>Quiet</title></channel></rss>')

        sec = SectionConfig(
            id='local', title='Local', mode='lead',
            feeds=[
                FeedConfig(name='Fail Feed', url='https://example.org/fail'),
                FeedConfig(name='Quiet Feed', url='https://example.org/quiet'),
            ],
        )
        stats = {}
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            items = fetch_section_items(
                client, BriefConfig(), sec, datetime.now(tz=timezone.utc), set(), feed_stats=stats,
            )
        self.assertEqual(items, [])
        self.assertFalse(stats['feed:local:Fail Feed']['ok'])
        self.assertTrue(stats['feed:local:Quiet Feed']['ok'])
        self.assertEqual(stats['feed:local:Quiet Feed']['items'], 0)

    def test_brief_health_report_captures_success_and_feed_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            health_path = folder / 'health.json'
            env_path = folder / 'custom.env'
            env_path.write_text('SMTP_FROM=custom@example.org\n')
            env = dict(PATH=os.environ['PATH'], NO_PROXY='*')
            with serve(ThreadingHTTPServer(('127.0.0.1', 0), Feed)) as url:
                config = {
                    'title': 'Health Gazette',
                    'weather': {'enabled': False},
                    'surf': {'enabled': False},
                    'sections': [{
                        'id': 'local',
                        'title': 'Local',
                        'mode': 'lead',
                        'feeds': [
                            {'name': 'Good Wire', 'url': url},
                            {'name': 'Quiet RSS', 'url': url + '/quiet-rss'},
                            {'name': 'Empty 200', 'url': url + '/empty'},
                            {'name': 'Non Feed XML', 'url': url + '/non-feed'},
                            {'name': 'Broken Wire',
                             'url': 'http://user:secretpass@127.0.0.1:1/bad.xml?api_key=TOPSECRET'},
                        ],
                    }],
                }
                (folder / 'sources.yaml').write_text(yaml.safe_dump(config))
                subprocess.run(
                    ['kindle-brief', 'build', '--dry-run', '--env-file', str(env_path),
                     '--out', 'out.epub', '--health-out', str(health_path)],
                    cwd=folder, env=env, check=True, timeout=30,
                )
            raw_health = health_path.read_text()
            self.assertNotIn('secretpass', raw_health)
            self.assertNotIn('TOPSECRET', raw_health)
            report = json.loads(raw_health)
            self.assertTrue(report['ok'])
            self.assertEqual(report['total_items'], 1)
            self.assertIsNone(report['fatal_error'])
            self.assertEqual(report['feeds']['feed:local:Good Wire']['items'], 2)
            self.assertTrue(report['feeds']['feed:local:Good Wire']['ok'])
            self.assertTrue(report['feeds']['feed:local:Quiet RSS']['ok'])
            self.assertEqual(report['feeds']['feed:local:Quiet RSS']['items'], 0)
            self.assertFalse(report['feeds']['feed:local:Empty 200']['ok'])
            self.assertFalse(report['feeds']['feed:local:Non Feed XML']['ok'])
            self.assertFalse(report['feeds']['feed:local:Broken Wire']['ok'])
            failures_by_key = {item['key']: item for item in report['failures']}
            self.assertEqual(
                set(failures_by_key),
                {'feed:local:Empty 200', 'feed:local:Non Feed XML', 'feed:local:Broken Wire'},
            )
            self.assertEqual(failures_by_key['feed:local:Empty 200']['error_class'], 'EmptyFeedError')
            self.assertEqual(failures_by_key['feed:local:Non Feed XML']['error_class'], 'UnrecognizedFeedError')
            self.assertNotIn('error', failures_by_key['feed:local:Broken Wire'])
            self.assertNotIn('url', failures_by_key['feed:local:Broken Wire'])
            self.assertIn('error_class', failures_by_key['feed:local:Broken Wire'])
            # --health-out colliding with state.json or default EPUB (even on malformed config) must not clobber.
            state_file = folder / 'state.json'
            state_file.write_text('{"issue_number": 9, "seen": {}}\n')
            bad_run = subprocess.run(
                ['kindle-brief', 'build', '--dry-run', '--state', str(state_file),
                 '--health-out', str(state_file)],
                cwd=folder, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(bad_run.returncode, 0)
            self.assertEqual(state_file.read_text(), '{"issue_number": 9, "seen": {}}\n')
            out_dir = folder / 'out'
            out_dir.mkdir()
            existing_epub = out_dir / 'Daily-Brief-2026-12-26.epub'
            existing_epub.write_bytes(b'PK\x03\x04EXISTING_EPUB_BYTES')
            backing_book = folder / 'book.data'
            backing_book.write_bytes(b'PK\x03\x04BACKING_BOOK_BYTES')
            linked_epub = out_dir / 'Daily-Brief-2026-12-27.epub'
            linked_epub.symlink_to(backing_book)
            (folder / 'sources.yaml').write_text('sections: [invalid: yaml: :\n')
            for target in (existing_epub, linked_epub, backing_book):
                bad_epub_run = subprocess.run(
                    ['kindle-brief', 'build', '--dry-run', '--health-out', str(target)],
                    cwd=folder, env=env, capture_output=True, text=True, timeout=30,
                )
                self.assertNotEqual(bad_epub_run.returncode, 0)
            self.assertEqual(existing_epub.read_bytes(), b'PK\x03\x04EXISTING_EPUB_BYTES')
            self.assertEqual(backing_book.read_bytes(), b'PK\x03\x04BACKING_BOOK_BYTES')
            # Leaf symlink AND parent directory swap after validation must not overwrite state.json.
            from brief.cli import _ensure_distinct_health_path, _open_pinned_parent_dir, _write_health_report_fd
            mid_health = folder / 'late-health.json'
            validated = _ensure_distinct_health_path(mid_health, [state_file], reserve_out_dir=None)
            dir_fd = _open_pinned_parent_dir(validated)
            try:
                mid_health.symlink_to(state_file)
                _write_health_report_fd(dir_fd, validated.name, {'ok': True})
            finally:
                os.close(dir_fd)
            self.assertEqual(state_file.read_text(), '{"issue_number": 9, "seen": {}}\n')
            self.assertFalse(mid_health.is_symlink())
            self.assertEqual(json.loads(mid_health.read_text()), {'ok': True})
            reports_health = folder / 'reports' / 'state.json'
            validated_rep = _ensure_distinct_health_path(reports_health, [state_file], reserve_out_dir=None)
            rep_fd = _open_pinned_parent_dir(validated_rep)
            try:
                (folder / 'reports').rename(folder / 'reports.orig')
                (folder / 'reports').symlink_to(folder)
                _write_health_report_fd(rep_fd, validated_rep.name, {'ok': True})
            finally:
                os.close(rep_fd)
            self.assertEqual(state_file.read_text(), '{"issue_number": 9, "seen": {}}\n')
            self.assertEqual(json.loads((folder / 'reports.orig' / 'state.json').read_text()), {'ok': True})
            # Existing directory or FIFO --health-out is rejected before build/delivery, preserving target and state.
            import stat
            existing_dir = folder / 'existing_dir'
            existing_dir.mkdir()
            fifo_path = folder / 'health.fifo'
            os.mkfifo(fifo_path)
            for non_reg in (existing_dir, fifo_path):
                res = subprocess.run(
                    ['kindle-brief', 'run', '--state', str(state_file), '--health-out', str(non_reg)],
                    cwd=folder, env=env, capture_output=True, text=True, timeout=30,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn('regular file', res.stderr)
            self.assertTrue(existing_dir.is_dir())
            self.assertTrue(stat.S_ISFIFO(os.lstat(fifo_path).st_mode))
            self.assertEqual(state_file.read_text(), '{"issue_number": 9, "seen": {}}\n')
            # Filesystem alias (hardlink / case-insensitive / bind-mount) of state.json is rejected without clobbering.
            alias_path = folder / 'STATE_ALIAS.json'
            os.link(state_file, alias_path)
            alias_res = subprocess.run(
                ['kindle-brief', 'build', '--dry-run', '--state', str(state_file), '--health-out', str(alias_path)],
                cwd=folder, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(alias_res.returncode, 0)
            self.assertIn('--health-out conflicts', alias_res.stderr)
            self.assertEqual(state_file.read_text(), '{"issue_number": 9, "seen": {}}\n')
            # Denied temp-file reservation fails before delivery/state.save, and write error preserves build error.
            from brief.cli import _run_build
            with (patch('brief.cli._reserve_health_temp', side_effect=PermissionError('read-only')),
                  patch('brief.cli.send_epub_to_kindle') as mock_send,
                  patch('brief.cli.StateStore.save') as mock_save):
                with self.assertRaises(PermissionError):
                    _run_build(
                        config_path=folder / 'sources.yaml', state_path=state_file, output_path=folder / 'o.epub',
                        ignore_state=False, save_state=True, send=True, health_out=folder / 'ro-health.json',
                    )
                mock_send.assert_not_called()
                mock_save.assert_not_called()
            with (patch('brief.cli.load_config', side_effect=RuntimeError('orig-build-boom')),
                  patch('brief.cli.os.replace', side_effect=OSError('disk-full'))):
                with self.assertRaisesRegex(RuntimeError, 'orig-build-boom'):
                    _run_build(
                        config_path=folder / 'sources.yaml', state_path=state_file, output_path=folder / 'o.epub',
                        ignore_state=True, save_state=False, send=False, health_out=folder / 'err-health.json',
                    )
            self.assertEqual(list(folder.glob('.health-*.tmp')), [])
            # Unreadable .env during build/run replaces a previous healthy report with a sanitized fatal report.
            prev_health = folder / 'prev-health.json'
            prev_health.write_text('{"ok": true}\n')
            with (patch('brief.cli.load_dotenv_if_present', side_effect=OSError('unreadable secret.env')),
                  patch('brief.cli.send_epub_to_kindle') as mock_send,
                  patch('brief.cli.StateStore.save') as mock_save):
                with self.assertRaises(OSError):
                    _run_build(
                        config_path=folder / 'sources.yaml', state_path=state_file, output_path=folder / 'o.epub',
                        ignore_state=False, save_state=True, send=True,
                        health_out=prev_health, env_path=folder / '.env',
                    )
                mock_send.assert_not_called()
                mock_save.assert_not_called()
            fatal_rep = json.loads(prev_health.read_text())
            self.assertFalse(fatal_rep['ok'])
            self.assertEqual(fatal_rep['fatal_error']['error_class'], 'OSError')
            self.assertNotIn('secret.env', prev_health.read_text())

    def test_brief_out_dir_and_keep_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            issues_dir = folder / 'issues'
            issues_dir.mkdir()
            old_1 = issues_dir / 'Daily-Brief-2020-01-01.epub'
            old_2 = issues_dir / 'Daily-Brief-2020-01-02.epub'
            keep_other = issues_dir / 'Keep-Me.epub'
            linked = issues_dir / 'Daily-Brief-2019-12-31.epub'
            backing = folder / 'backing.epub'
            for p, data in [(old_1, b'old1'), (old_2, b'old2'), (keep_other, b'note'), (backing, b'sym')]:
                p.write_bytes(data)
            linked.symlink_to(backing)

            env = dict(PATH=os.environ['PATH'], NO_PROXY='*')
            with serve(ThreadingHTTPServer(('127.0.0.1', 0), Feed)) as url:
                config = {
                    'title': 'KOReader Gazette',
                    'weather': {'enabled': False},
                    'surf': {'enabled': False},
                    'sections': [{'id': 'local', 'title': 'Local', 'mode': 'lead',
                                  'feeds': [{'name': 'Wire', 'url': url}]}],
                }
                (folder / 'sources.yaml').write_text(yaml.safe_dump(config))
                # --health-out inside --out-dir must be rejected.
                bad = subprocess.run(
                    ['kindle-brief', 'build', '--out-dir', str(issues_dir),
                     '--health-out', str(issues_dir / 'health.json')],
                    cwd=folder, env=env, capture_output=True, text=True, timeout=30,
                )
                self.assertNotEqual(bad.returncode, 0)
                self.assertIn('--health-out conflicts', bad.stderr)

                # Build into --out-dir with --keep-issues 2 prunes old_1 while keeping newest 2 + unrelated/symlink.
                subprocess.run(
                    ['kindle-brief', 'build', '--out-dir', str(issues_dir), '--keep-issues', '2',
                     '--state', str(folder / 'state.json'), '--health-out', str(folder / 'health.json')],
                    cwd=folder, env=env, check=True, timeout=30,
                )
            built = sorted(p.name for p in issues_dir.glob('Daily-Brief-*.epub') if not p.is_symlink())
            self.assertEqual(len(built), 2)
            self.assertNotIn('Daily-Brief-2020-01-01.epub', built)
            self.assertIn('Daily-Brief-2020-01-02.epub', built)
            self.assertTrue(keep_other.exists())
            self.assertTrue(linked.is_symlink())
            self.assertEqual(list(issues_dir.glob('.*.tmp')), [])

    def test_brief_to_mail_and_kindle(self):
        asyncio.run(self.with_inbox())

    async def with_inbox(self):
        inbox = Inbox()
        loop = asyncio.get_running_loop()
        async with await loop.create_server(lambda: SMTP(inbox, hostname='localhost'), '127.0.0.1', 0) as smtp:
            with tempfile.TemporaryDirectory() as tmp:
                await asyncio.to_thread(self.exercise, Path(tmp), smtp.sockets[0].getsockname()[1], inbox)

    def exercise(self, folder, port, inbox):
        # No inherited SMTP configuration or production state. The CLI loads .env from cwd.
        env = dict(PATH=os.environ['PATH'], SMTP_HOST='127.0.0.1', SMTP_PORT=str(port),
                   SMTP_FROM='sender@example.org', KINDLE_EMAIL='device@example.org', NO_PROXY='*')
        book = folder / 'paper.epub'
        history = folder / 'state.json'
        with serve(ThreadingHTTPServer(('127.0.0.1', 0), Feed)) as url:
            config = {'title': 'Test Gazette', 'sections': [{'id': 'local', 'title': 'Local',
                      'mode': 'lead', 'feeds': [{'name': 'Wire', 'url': url}]}]}
            (folder / 'sources.yaml').write_text(yaml.safe_dump(config))
            command = ['kindle-brief', 'run', '--out', book.name]
            subprocess.run([*command, '--dry-run'], cwd=folder, env=env, check=True, timeout=30)
            self.assertTrue(book.exists())
            self.assertFalse(history.exists())
            self.assertFalse(inbox.messages)
            subprocess.run(command, cwd=folder, env=env, check=True, timeout=30)
            before = history.read_bytes()
            subprocess.run(command, cwd=folder, env=env, check=True, timeout=30)
            self.assertEqual(history.read_bytes(), before)
        self.assertEqual(len(inbox.messages), 1)
        attachment, = inbox.messages[0].iter_attachments()
        self.assertEqual(attachment.get_payload(decode=True), book.read_bytes())
        with ZipFile(book) as archive:
            self.assertIsNone(archive.testzip())
            for name in archive.namelist():
                if name.endswith(('.xml', '.xhtml', '.ncx', '.opf')):
                    ElementTree.fromstring(archive.read(name))
            front = ElementTree.fromstring(archive.read('EPUB/00_front.xhtml'))
            link = front.find('.//{*}a').get('href')
            article = ElementTree.fromstring(archive.read('EPUB/' + link))
            text = ''.join(article.itertext())
            self.assertIn('Strong winds.', text)
            self.assertNotIn('Same report', text)
            self.assertNotIn('free app', text)
        output = folder / 'books'
        with patch.multiple(app, OUTPUT_DIR=output, INDEX_FILE=output / 'imports.json'):
            server = app.ConverterServer(('127.0.0.1', 0), app.Handler, '127.0.0.1', app.converter_path())
            with serve(server) as address, sync_playwright() as pw:
                chrome = os.environ.get('CHROME_PATH')
                browser = pw.chromium.launch(executable_path=chrome, channel=None if chrome else 'chrome')
                page = browser.new_page()
                page.goto(address)
                bad = page.request.post(address + '/api/convert?filename=bad.epub', data=b'not a zip')
                self.assertEqual(bad.status, 400)
                self.assertEqual(page.request.get(address + '/api/imports').json()['imports'], [])
                page.locator('#importCommand.selected').wait_for()
                with page.expect_file_chooser() as picker:
                    page.locator('#importCommand').click()
                picker.value.set_files(str(book))
                page.locator('#result').wait_for(timeout=90000)
                kindle = page.locator('#kindleUrl').inner_text()
                page.locator('#importView .back').click()
                page.locator('#importsCommand').click()
                self.assertEqual(page.locator('#imports .address').inner_text(), kindle)
                response = page.request.get(kindle)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.body()[60:68], b'BOOKMOBI')
                browser.close()
