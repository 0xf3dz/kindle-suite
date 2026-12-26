import errno
import json
import os
import socket
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.publish import publish, validate, verify
from scripts.submit import require_text, require_workflow_clearance, snapshot, tested_push


class Review(unittest.TestCase):
    def test_rejection_mentions_owner_once_and_blocks_merge(self):
        result = {'repo': 'owner/project', 'head': 'new', 'decision': 'REQUEST_CHANGES',
                  'reason': 'The export omits the last article.'}
        saved = {'user': {'login': 'github-actions[bot]'}, 'commit_id': 'new',
                 'state': 'CHANGES_REQUESTED', 'html_url': 'https://example.org/review'}
        with patch('scripts.publish.api', side_effect=[saved, TimeoutError(), {}]) as api:
            with self.assertRaises(TimeoutError):
                publish(3, result, [[]])
            saved['body'] = api.call_args_list[0].kwargs['body']
            publish(3, result, [[saved]])
            review, _, status = api.call_args_list
            self.assertEqual(review.kwargs['event'], 'REQUEST_CHANGES')
            self.assertEqual(saved['body'].count('@owner'), 1)
            self.assertIn(result['reason'], saved['body'])
            self.assertEqual(status.args, ('statuses/new',))
            self.assertEqual(status.kwargs['state'], 'failure')
            self.assertEqual(status.kwargs['target_url'], saved['html_url'])

    def test_replay_after_rejection(self):
        review = {'user': {'login': 'github-actions[bot]'}, 'commit_id': 'new', 'state': 'CHANGES_REQUESTED'}
        with self.assertRaises(SystemExit):
            publish(3, {'decision': 'APPROVE', 'head': 'new'}, [[], [review]])

    def test_repair_missing_status(self):
        result = {'repo': 'owner/project', 'decision': 'APPROVE', 'reason': 'ok', 'head': 'new'}
        saved = {'user': {'login': 'github-actions[bot]'}, 'commit_id': 'new',
                 'state': 'APPROVED', 'html_url': 'https://example.org/review'}
        with patch('scripts.publish.api', side_effect=[saved, TimeoutError(), {}]) as api:
            with self.assertRaises(TimeoutError):
                publish(3, result, [[]])
            saved['body'] = api.call_args_list[0].kwargs['body']
            publish(3, result, [[saved]])
            self.assertEqual([c.args[0] for c in api.call_args_list],
                             ['pulls/3/reviews', 'statuses/new', 'statuses/new'])
            self.assertEqual(api.call_args.kwargs['target_url'], saved['html_url'])
            self.assertEqual(api.call_args.kwargs['state'], 'success')
            self.assertNotIn('@owner', saved['body'])

    def test_workflow_push_needs_current_clearance(self):
        for name in ('.github/workflows/new.yml', 'scripts/checks.Dockerfile', 'scripts/submit.py', 'scripts/publish.py',
                     'kindle-brief/pyproject.toml', 'kindle-brief/uv.lock'):
            paths = f'app.py\0{name}\0'.encode()
            for previous in ('', 'old'):
                with self.assertRaises(SystemExit):
                    require_workflow_clearance(paths, previous, 'new')
            require_workflow_clearance(paths, 'new', 'new')

    def test_forced_text_binary_stays_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(['git', 'init', '-q', tmp], check=True)
            with patch.dict(os.environ, GIT_DIR=str(Path(tmp) / '.git'), GIT_WORK_TREE=tmp):
                def git(*args, data=''):
                    return subprocess.check_output(['git', *args], input=data, text=True).strip()

                Path(tmp, '.git', 'info', 'attributes').write_text('payload.bin diff\n')
                base = git('mktree')
                oid = git('hash-object', '-w', '--stdin', data='text\0binary')
                head = git('mktree', data=f'100644 blob {oid}\tpayload.bin\n')
                self.assertTrue(git('diff', '--numstat', base, head).startswith('1\t0\t'))
                with patch('scripts.submit.require_clean'), patch('scripts.submit.run') as run:
                    with self.assertRaisesRegex(SystemExit, '[Bb]inary'):
                        tested_push(base, head, 'topic', False)
                    run.assert_not_called()

    def test_deleted_binary_stays_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(['git', 'init', '-q', tmp], check=True)
            with patch.dict(os.environ, GIT_DIR=str(Path(tmp) / '.git'), GIT_WORK_TREE=tmp):
                def git(*args, data=''):
                    return subprocess.check_output(['git', *args], input=data, text=True).strip()

                def commit(tree, *args):
                    return git('-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                               'commit-tree', tree, '-m', 'fixture', *args)

                base = commit(git('mktree'))
                binary = git('hash-object', '-w', '--stdin', data='\0binary')
                middle = commit(git('mktree', data=f'100644 blob {binary}\told.bin\n'), '-p', base)
                text = git('hash-object', '-w', '--stdin', data='visible')
                head = commit(git('mktree', data=f'100644 blob {text}\ttext\n'), '-p', middle)
                with patch('scripts.submit.require_clean'), patch('scripts.submit.run') as run:
                    with self.assertRaisesRegex(SystemExit, '[Bb]inary'):
                        tested_push(base, head, 'topic', False)
                    run.assert_not_called()

    def test_snapshot_includes_export_ignored_files(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as archive:
            def git(*args, data):
                return subprocess.check_output(['git', '-C', tmp, *args], input=data, text=True).strip()

            git('init', '-q', data='')
            attrs = git('hash-object', '-w', '--stdin', data='test.py export-ignore\n')
            test = git('hash-object', '-w', '--stdin', data='raise AssertionError\n')
            tree = git('mktree', data=f'100644 blob {attrs}\t.gitattributes\n100644 blob {test}\ttest.py\n')
            with patch.dict(os.environ, GIT_DIR=str(Path(tmp) / '.git')):
                snapshot(tree, archive)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as tar:
                self.assertEqual(tar.extractfile('test.py').read(), b'raise AssertionError\n')

    def test_mixed_binary_diff(self):
        with tempfile.TemporaryDirectory() as temp:
            old, new = Path(temp) / 'old', Path(temp) / 'new'
            old.mkdir()
            new.mkdir()
            (new / 'text').write_text('review me')
            (new / 'binary').write_bytes(b'\0binary')
            result = subprocess.run(['git', 'diff', '--no-index', '--numstat', '-z', old, new],
                                    env={**os.environ, 'LANGUAGE': 'fr'}, capture_output=True)
            self.assertEqual(result.returncode, 1)
            with self.assertRaises(SystemExit):
                require_text(result.stdout)

    @unittest.skipUnless(os.environ.get('SUITE_ISOLATED'), 'container boundary only')
    def test_no_signer_or_host_credentials(self):
        self.assertFalse(Path('.git').exists())
        self.assertFalse(Path('/var/run/docker.sock').exists())
        for address in ('192.0.2.1', '10.0.0.1'):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                with self.assertRaises(OSError) as blocked:
                    probe.connect((address, 443))
                self.assertEqual(blocked.exception.errno, errno.ENETUNREACH)
        for key, value in os.environ.items():
            if key.upper() in {'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'FTP_PROXY', 'ALL_PROXY'}:
                self.assertFalse(value, key)
        self.assertFalse({'SSH_AUTH_SOCK', 'GH_TOKEN', 'GITHUB_TOKEN', 'SMTP_PASSWORD'} & os.environ.keys())

    def test_cannot_turn_rejection_into_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            key = Path(temp) / 'key'
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key], check=True)
            public = key.with_suffix('.pub').read_text()
            receipt = json.dumps({'decision': 'REQUEST_CHANGES'})
            signature = subprocess.check_output(['ssh-keygen', '-Y', 'sign', '-f', key,
                                                 '-n', 'kindle-suite-review'], text=True, input=receipt)
            self.assertEqual(verify(public, receipt, signature)['decision'], 'REQUEST_CHANGES')
            with self.assertRaises(subprocess.CalledProcessError):
                verify(public, receipt.replace('REQUEST_CHANGES', 'APPROVE'), signature)

    def test_reject_wrong_revision(self):
        repo = 'owner/project'
        pr = {'state': 'open', 'head': {'repo': {'full_name': repo}, 'sha': 'h'},
              'base': {'ref': 'main', 'sha': 'b'}}
        receipt = {'repo': repo, 'head': 'h', 'base': 'b', 'decision': 'APPROVE'}
        for field in ('head', 'base', 'repo', 'decision'):
            with self.subTest(field=field), self.assertRaises(SystemExit):
                validate({**receipt, field: 'other'}, repo, pr)
