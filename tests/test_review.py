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
from scripts.review_worker import (
    AGY_DENY_SETTINGS,
    build_review_payload,
    cold_review,
    has_existing_verdict,
    needs_workflow_clearance,
    review_pr,
)
from scripts.revision_worker import (
    agy_revision_settings,
    collect_sandbox_changes,
    has_trusted_changes,
    require_regular_tree,
    revise_pr,
)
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
        for name in ('.github/workflows/new.yml', 'scripts/checks.Dockerfile', 'scripts/submit.py',
                     'scripts/publish.py', 'scripts/review_worker.py', 'scripts/revision_worker.py',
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

    def test_worker_skips_fork_and_existing_verdicts(self):
        repo = 'owner/project'
        fork_pr = {'number': 4, 'state': 'open', 'base': {'ref': 'main', 'sha': 'b'},
                   'head': {'repo': {'full_name': 'other/project'}, 'sha': 'h'}}
        self.assertFalse(review_pr(repo, fork_pr, Path('key'), 'tok', {}))
        self.assertTrue(has_existing_verdict(
            [[{'user': {'login': 'github-actions[bot]'}, 'commit_id': 'h', 'state': 'APPROVED'}]], 'h'))
        self.assertFalse(has_existing_verdict(
            [[{'user': {'login': 'github-actions[bot]'}, 'commit_id': 'old', 'state': 'APPROVED'}]], 'h'))

    def test_worker_dispatches_rejection_when_isolated_tests_fail(self):
        repo = 'owner/project'
        pr = {'number': 7, 'state': 'open', 'base': {'ref': 'main', 'sha': 'b'},
              'head': {'repo': {'full_name': repo}, 'sha': 'h'}}
        state = {}
        clearance = subprocess.CompletedProcess([], 1, stdout='', stderr='')
        with (patch('scripts.review_worker.gh_api', return_value=[[]]),
              patch('scripts.review_worker.run'),
              patch('scripts.review_worker.subprocess.check_output', return_value=b'app.py\0'),
              patch('scripts.review_worker.subprocess.run', return_value=clearance),
              patch('scripts.review_worker.review_diff', return_value='diff --git a/a b/a'),
              patch('scripts.review_worker.build_review_payload', return_value='payload'),
              patch('scripts.review_worker.isolated_check', side_effect=RuntimeError('E2E failed')),
              patch('scripts.review_worker.cold_review') as cold,
              patch('scripts.review_worker.dispatch_verdict') as dispatch):
            self.assertTrue(review_pr(repo, pr, Path('key'), 'tok', state))
            cold.assert_not_called()
            dispatch.assert_called_once()
            verdict = dispatch.call_args.args[4]
            self.assertEqual(verdict['decision'], 'REQUEST_CHANGES')
            self.assertIn('E2E failed', verdict['reason'])
            self.assertIn('7:b:h', state)

    def test_worker_blocks_uncleared_trusted_paths(self):
        repo = 'owner/project'
        pr = {'number': 8, 'state': 'open', 'base': {'ref': 'main', 'sha': 'b'},
              'head': {'repo': {'full_name': repo}, 'sha': 'h'}}
        state = {}
        clearance = subprocess.CompletedProcess([], 1, stdout='', stderr='')
        self.assertTrue(needs_workflow_clearance(b'scripts/review_worker.py\0'))
        self.assertTrue(needs_workflow_clearance(b'.github/workflows/checks.yml\0'))
        self.assertFalse(needs_workflow_clearance(b'app.py\0'))
        with (patch('scripts.review_worker.gh_api', return_value=[[]]),
              patch('scripts.review_worker.run'),
              patch('scripts.review_worker.subprocess.check_output', return_value=b'scripts/review_worker.py\0'),
              patch('scripts.review_worker.subprocess.run', return_value=clearance),
              patch('scripts.review_worker.isolated_check') as check,
              patch('scripts.review_worker.dispatch_verdict') as dispatch):
            self.assertFalse(review_pr(repo, pr, Path('key'), 'tok', state))
            check.assert_not_called()
            dispatch.assert_not_called()
            self.assertEqual(state, {})

    def test_worker_rejects_timeout_and_symlinks(self):
        repo = 'owner/project'
        pr = {'number': 9, 'state': 'open', 'base': {'ref': 'main', 'sha': 'b'},
              'head': {'repo': {'full_name': repo}, 'sha': 'h'}}
        state = {}
        clearance = subprocess.CompletedProcess([], 1, stdout='', stderr='')
        with (patch('scripts.review_worker.gh_api', return_value=[[]]),
              patch('scripts.review_worker.run'),
              patch('scripts.review_worker.subprocess.check_output', return_value=b'app.py\0'),
              patch('scripts.review_worker.subprocess.run', return_value=clearance),
              patch('scripts.review_worker.review_diff', return_value='diff --git a/a b/a'),
              patch('scripts.review_worker.build_review_payload', return_value='payload'),
              patch('scripts.review_worker.isolated_check', side_effect=subprocess.TimeoutExpired('docker', 900)),
              patch('scripts.review_worker.dispatch_verdict') as dispatch):
            self.assertTrue(review_pr(repo, pr, Path('key'), 'tok', state))
            self.assertEqual(dispatch.call_args.args[4]['decision'], 'REQUEST_CHANGES')
            self.assertIn('9:b:h', state)
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(['git', 'init', '-q', tmp], check=True)
            with patch.dict(os.environ, GIT_DIR=str(Path(tmp) / '.git'), GIT_WORK_TREE=tmp):
                def git(*args, data=''):
                    return subprocess.check_output(['git', *args], input=data, text=True).strip()

                base = git('mktree')
                oid = git('hash-object', '-w', '--stdin', data='/etc/passwd')
                head = git('mktree', data=f'120000 blob {oid}\tlink\n')
                with self.assertRaises(ValueError):
                    build_review_payload(base, head, 'DIFF')

    def test_worker_payload_includes_proposed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(['git', 'init', '-q', tmp], check=True)
            with patch.dict(os.environ, GIT_DIR=str(Path(tmp) / '.git'), GIT_WORK_TREE=tmp):
                def git(*args, data=''):
                    return subprocess.check_output(['git', *args], input=data, text=True).strip()

                base = git('mktree')
                oid = git('hash-object', '-w', '--stdin', data='print("hello")\n')
                head = git('mktree', data=f'100644 blob {oid}\thello.py\n')
                payload = build_review_payload(base, head, 'DIFF')
                self.assertIn('=== UNIFIED DIFF ===', payload)
                self.assertIn('=== PROPOSED FILE: hello.py ===', payload)
                self.assertIn('print("hello")', payload)

    def test_cold_review_falls_back_to_secondary_model(self):
        good = json.dumps({'status': 'SUCCESS',
                           'structured_output': {'decision': 'APPROVE', 'reason': 'Checked diff and tests.'}})
        with patch('scripts.review_worker.output',
                   side_effect=[subprocess.CalledProcessError(1, 'omp'), good]) as mock_out:
            result = cold_review('DIFF_BODY', models='primary/model,agy')
            self.assertEqual(result['decision'], 'APPROVE')
            self.assertEqual(mock_out.call_count, 2)
            self.assertIn('--model=primary/model', mock_out.call_args_list[0].args)
            self.assertEqual(mock_out.call_args_list[1].args[0], 'agy')
            self.assertIn('DIFF_BODY', mock_out.call_args_list[1].args[2])
            self.assertIn('--settings', mock_out.call_args_list[1].args)
            self.assertIn(AGY_DENY_SETTINGS, mock_out.call_args_list[1].args)

    def test_revision_worker_escalates_trusted_paths_and_retry_limit(self):
        repo = 'owner/project'
        pr = {'number': 12, 'state': 'open', 'base': {'ref': 'main', 'sha': 'b'},
              'head': {'ref': 'fix/demo', 'repo': {'full_name': repo}, 'sha': 'h1'}}
        review = {'user': {'login': 'github-actions[bot]'}, 'commit_id': 'h1',
                  'state': 'CHANGES_REQUESTED', 'body': 'Fix bug.'}
        self.assertTrue(has_trusted_changes(b'scripts/revision_worker.py\0'))
        state = {}
        with (patch('scripts.revision_worker.gh_api', return_value=[[review]]),
              patch('scripts.revision_worker.run'),
              patch('scripts.revision_worker.subprocess.check_output', return_value=b'scripts/submit.py\0'),
              patch('scripts.revision_worker.post_comment') as comment,
              patch('scripts.revision_worker.run_revision_agent') as agent):
            self.assertTrue(revise_pr(repo, pr, 'tok', state, max_attempts=2))
            agent.assert_not_called()
            comment.assert_called_once()
            self.assertIn('@owner', comment.call_args.args[2])
            self.assertTrue(state['12']['escalated'])

        state_limit = {'12': {'attempts': 2, 'last_head': 'h0', 'escalated': False}}
        with (patch('scripts.revision_worker.gh_api', return_value=[[review]]),
              patch('scripts.revision_worker.run'),
              patch('scripts.revision_worker.require_regular_tree'),
              patch('scripts.revision_worker.subprocess.check_output',
                    side_effect=[b'app.py\0', b'1\t0\tapp.py\0']),
              patch('scripts.revision_worker.post_comment') as comment,
              patch('scripts.revision_worker.run_revision_agent') as agent):
            self.assertTrue(revise_pr(repo, pr, 'tok', state_limit, max_attempts=2))
            agent.assert_not_called()
            comment.assert_called_once()
            self.assertIn('limit (2) reached', comment.call_args.args[2])
            self.assertTrue(state_limit['12']['escalated'])

    def test_revision_worker_retries_after_failed_attempt_one_and_escalates_on_two(self):
        repo = 'owner/project'
        pr = {'number': 13, 'state': 'open', 'base': {'ref': 'main', 'sha': 'b'},
              'head': {'ref': 'fix/retry', 'repo': {'full_name': repo}, 'sha': 'h1'}}
        review = {'user': {'login': 'github-actions[bot]'}, 'commit_id': 'h1',
                  'state': 'CHANGES_REQUESTED', 'body': 'Fix bug.'}
        state = {}
        with (patch('scripts.revision_worker.gh_api', return_value=[[review]]),
              patch('scripts.revision_worker.run'),
              patch('scripts.revision_worker.require_regular_tree'),
              patch('scripts.revision_worker.extract_clean_tree', return_value={'app.py': b'x\n'}),
              patch('scripts.revision_worker.run_revision_agent', side_effect=RuntimeError('boom')),
              patch('scripts.revision_worker.subprocess.check_output',
                    side_effect=[b'app.py\0', b'1\t0\tapp.py\0', b'app.py\0', b'1\t0\tapp.py\0']),
              patch('scripts.revision_worker.post_comment') as comment):
            self.assertTrue(revise_pr(repo, pr, 'tok', state, max_attempts=2))
            self.assertEqual(state['13']['attempts'], 1)
            self.assertEqual(state['13']['last_head'], '')
            self.assertFalse(state['13']['escalated'])
            self.assertTrue(revise_pr(repo, pr, 'tok', state, max_attempts=2))
            self.assertEqual(state['13']['attempts'], 2)
            self.assertEqual(state['13']['last_head'], 'h1')
            self.assertTrue(state['13']['escalated'])
            self.assertIn('@owner', comment.call_args.args[2])

    def test_revision_worker_rejects_trusted_binary_git_and_symlinks(self):
        resolved = Path('/tmp/work').resolve()
        settings = json.loads(agy_revision_settings(resolved))
        self.assertIn('command(*)', settings['permissions']['deny'])
        self.assertIn(f'write_file({resolved}/.git)', settings['permissions']['deny'])
        self.assertIn('read_file(/opt/)', settings['permissions']['deny'])
        with tempfile.TemporaryDirectory() as tmp:
            baseline = {'app.py': b'ok\n'}
            (Path(tmp) / 'app.py').write_bytes(b'ok\n')
            (Path(tmp) / 'scripts').mkdir()
            (Path(tmp) / 'scripts/submit.py').write_text('hacked\n')
            with self.assertRaisesRegex(ValueError, 'trusted path'):
                collect_sandbox_changes(tmp, baseline)
            (Path(tmp) / 'scripts/submit.py').unlink()
            (Path(tmp) / 'bin.dat').write_bytes(b'\0binary')
            with self.assertRaisesRegex(ValueError, 'binary'):
                collect_sandbox_changes(tmp, baseline)
            (Path(tmp) / 'bin.dat').unlink()
            (Path(tmp) / '.git').write_text('gitdir: /tmp/evil\n')
            with self.assertRaisesRegex(ValueError, 'trusted path'):
                collect_sandbox_changes(tmp, baseline)
            (Path(tmp) / '.git').unlink()
            (Path(tmp) / 'sym').symlink_to('/etc/hostname')
            with self.assertRaisesRegex(ValueError, 'non-regular'):
                collect_sandbox_changes(tmp, baseline)
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(['git', 'init', '-q', tmp], check=True)
            with patch.dict(os.environ, GIT_DIR=str(Path(tmp) / '.git'), GIT_WORK_TREE=tmp):
                def git(*args, data=''):
                    return subprocess.check_output(['git', *args], input=data, text=True).strip()

                oid = git('hash-object', '-w', '--stdin', data='/etc/passwd')
                head = git('mktree', data=f'120000 blob {oid}\tlink\n')
                with self.assertRaisesRegex(ValueError, 'Non-regular'):
                    require_regular_tree(head)
