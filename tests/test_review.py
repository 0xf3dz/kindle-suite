import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.publish import require_unreviewed, validate, verify
from scripts.submit import require_text, require_workflow_clearance, snapshot


class Review(unittest.TestCase):
    def test_replay_after_rejection(self):
        review = {'user': {'login': 'github-actions[bot]'}, 'commit_id': 'new', 'state': 'CHANGES_REQUESTED'}
        with self.assertRaises(SystemExit):
            require_unreviewed([[], [review]], 'new')
        require_unreviewed([[]], 'new')  # A separate PR has its own native review history.
        require_unreviewed([[review]], 'fixed')

    def test_workflow_push_needs_current_clearance(self):
        paths = b'app.py\0.github/workflows/new.yml\0'
        for previous in ('', 'old'):
            with self.assertRaises(SystemExit):
                require_workflow_clearance(paths, previous, 'new')
        require_workflow_clearance(paths, 'new', 'new')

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
