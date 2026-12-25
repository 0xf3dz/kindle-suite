import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.publish import validate, verify
from scripts.submit import require_text


class Review(unittest.TestCase):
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
