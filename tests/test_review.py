import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.publish import validate, verify


class Review(unittest.TestCase):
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
