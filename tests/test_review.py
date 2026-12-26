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
    AGY_DENY_SETTINGS as REVISION_AGY_DENY_SETTINGS,
    apply_structured_edits,
    commit_validated_changes,
    has_trusted_changes,
    load_tree_blobs,
    revise_pr,
    run_revision_agent,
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
        good = json.dumps({'event': 'result', 'result': {
            'status': 'SUCCESS',
            'structured_output': {'decision': 'APPROVE', 'reason': 'Checked diff and tests.'},
        }}) + '\n'
        with patch('scripts.review_worker.output',
                   side_effect=[subprocess.CalledProcessError(1, 'omp'), good]) as mock_out:
            result = cold_review('DIFF_BODY', models='primary/model,agy')
            self.assertEqual(result['decision'], 'APPROVE')
            self.assertEqual(mock_out.call_count, 2)
            self.assertIn('--model=primary/model', mock_out.call_args_list[0].args)
            self.assertEqual(mock_out.call_args_list[1].args[0], 'agy')
            self.assertIn('DIFF_BODY', mock_out.call_args_list[1].kwargs['input'])
            self.assertIn('--settings', mock_out.call_args_list[1].args)
            self.assertIn(AGY_DENY_SETTINGS, mock_out.call_args_list[1].args)

    def test_revision_worker_escalates_trusted_paths_and_retry_limit(self):
        repo = 'owner/project'
        pr = {'number': 12, 'state': 'open', 'base': {'ref': 'main', 'sha': 'b'},
              'head': {'ref': 'fix/demo', 'repo': {'full_name': repo}, 'sha': 'h1'}}
        review = {'user': {'login': 'github-actions[bot]'}, 'commit_id': 'h1',
                  'state': 'CHANGES_REQUESTED', 'body': 'Fix bug.'}
        self.assertTrue(has_trusted_changes(b'scripts/revision_worker.py\0'))
        self.assertTrue(has_trusted_changes(b'.gemini/settings.json\0'))
        self.assertTrue(has_trusted_changes(b'AGENTS.md\0'))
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
              patch('scripts.revision_worker.load_tree_blobs', return_value={'app.py': b'x\n'}),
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
                  'state': 'CHANGES_REQUESTED', 'body': '@owner Fix bug.'}
        state = {}
        with (patch('scripts.revision_worker.gh_api', return_value=[[review]]),
              patch('scripts.revision_worker.run'),
              patch('scripts.revision_worker.load_tree_blobs', return_value={'app.py': b'x\n'}),
              patch('scripts.revision_worker.build_revision_context', return_value='CONTEXT'),
              patch('scripts.revision_worker.run_revision_agent', side_effect=RuntimeError('@owner failed')),
              patch('scripts.revision_worker.subprocess.check_output',
                    side_effect=[b'app.py\0', b'1\t0\tapp.py\0', b'app.py\0', b'1\t0\tapp.py\0']),
              patch('scripts.revision_worker.post_comment') as comment):
            self.assertTrue(revise_pr(repo, pr, 'tok', state, max_attempts=2))
            self.assertEqual(state['13']['attempts'], 1)
            self.assertEqual(state['13']['last_head'], '')
            self.assertFalse(state['13']['escalated'])
            self.assertNotIn('@owner', comment.call_args.args[2])
            self.assertTrue(revise_pr(repo, pr, 'tok', state, max_attempts=2))
            self.assertEqual(state['13']['attempts'], 2)
            self.assertEqual(state['13']['last_head'], 'h1')
            self.assertTrue(state['13']['escalated'])
            self.assertIn('@owner', comment.call_args.args[2])

    def test_revision_worker_validates_structured_edits_and_tree(self):
        baseline = {'app.py': b'x = 1\n', 'old.py': b'old\n', 'img.png': b'\0png'}
        updated, deleted = apply_structured_edits(baseline, [
            {'path': 'app.py', 'action': 'replace', 'old_text': 'x = 1', 'new_text': 'x = 2'},
            {'path': 'new.py', 'action': 'write', 'old_text': '', 'new_text': 'ok = True\n'},
            {'path': 'old.py', 'action': 'delete', 'old_text': '', 'new_text': ''},
        ])
        self.assertEqual(updated, {'app.py': b'x = 2\n', 'new.py': b'ok = True\n'})
        self.assertEqual(deleted, ['old.py'])
        for bad_path in ('scripts/submit.py', '.github/workflows/x.yml', '.git/config',
                         '.gemini/settings.json', 'AGENTS.md', '../escape.py', '/abs.py', 'a\\b.py'):
            with self.assertRaises(ValueError):
                apply_structured_edits(baseline, [
                    {'path': bad_path, 'action': 'write', 'old_text': '', 'new_text': 'bad\n'},
                ])
        with self.assertRaisesRegex(ValueError, 'binary'):
            apply_structured_edits(baseline, [
                {'path': 'app.py', 'action': 'write', 'old_text': '', 'new_text': 'a\0b'},
            ])
        with self.assertRaisesRegex(ValueError, 'matched 0 times'):
            apply_structured_edits(baseline, [
                {'path': 'app.py', 'action': 'replace', 'old_text': 'missing', 'new_text': 'x'},
            ])
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            apply_structured_edits(baseline, [
                {'path': 'app.py/sub.py', 'action': 'write', 'old_text': '', 'new_text': 'x\n'},
            ])
        with self.assertRaisesRegex(ValueError, 'no file changes'):
            apply_structured_edits(baseline, [
                {'path': 'app.py', 'action': 'write', 'old_text': '', 'new_text': 'x = 1\n'},
            ])
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(['git', 'init', '-q', tmp], check=True)
            with patch.dict(os.environ, GIT_DIR=str(Path(tmp) / '.git'), GIT_WORK_TREE=tmp):
                def git(*args, data=''):
                    return subprocess.check_output(['git', *args], input=data, text=True).strip()

                oid = git('hash-object', '-w', '--stdin', data='/etc/passwd')
                head = git('mktree', data=f'120000 blob {oid}\tlink\n')
                with self.assertRaisesRegex(ValueError, 'Non-regular'):
                    load_tree_blobs(head)

    def test_revision_agent_is_toolless_and_sanitizes_errors(self):
        good = json.dumps({'status': 'SUCCESS', 'structured_output': {
            'summary': 'Fix bug',
            'edits': [{'path': 'app.py', 'action': 'replace', 'old_text': 'x = 1', 'new_text': 'x = 2'}],
        }})
        seen_cwd_entries = []

        def fake_run(args, cwd, env, input=None, capture_output=True, text=True, timeout=None):
            seen_cwd_entries.append(list(Path(cwd).iterdir()))
            if args[0] == 'omp':
                return subprocess.CompletedProcess(args, 1, stdout='', stderr='quota exceeded for @owner')
            return subprocess.CompletedProcess(args, 0, stdout=good, stderr='')

        with patch('scripts.revision_worker.subprocess.run', side_effect=fake_run) as mock_run:
            plan = run_revision_agent('DIFF_CONTEXT', '@owner fix x', models='primary/model,agy')
            self.assertEqual(plan['edits'][0]['path'], 'app.py')
            self.assertEqual(seen_cwd_entries, [[], []])
            omp_args = mock_run.call_args_list[0].args[0]
            agy_args = mock_run.call_args_list[1].args[0]
            self.assertIn('--no-tools', omp_args)
            self.assertIn('--settings', agy_args)
            self.assertIn(REVISION_AGY_DENY_SETTINGS, agy_args)
            self.assertIn('--json-schema', agy_args)

        fail = subprocess.CompletedProcess(['agy', '-p', 'SECRET_PROMPT'], 1, stdout='', stderr='auth error @owner')
        with patch('scripts.revision_worker.subprocess.run', return_value=fail):
            with self.assertRaises(RuntimeError) as ctx:
                run_revision_agent('SECRET_DIFF', '@owner SECRET_FEEDBACK', models='agy')
            err = str(ctx.exception)
            self.assertIn('exited with code 1', err)
            self.assertIn('auth error', err)
            self.assertNotIn('SECRET_PROMPT', err)
            self.assertNotIn('SECRET_DIFF', err)
            self.assertNotIn('SECRET_FEEDBACK', err)
            self.assertNotIn('--settings', err)
            self.assertNotIn('@owner', err)

    def test_revision_commit_handles_dir_file_swaps_literal_paths_and_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(['git', 'init', '-q', tmp], check=True)
            subprocess.run(['git', '-C', tmp, 'config', 'user.name', 'Test'], check=True)
            subprocess.run(['git', '-C', tmp, 'config', 'user.email', 'test@example.org'], check=True)
            (Path(tmp) / 'swap').write_text('file\n')
            (Path(tmp) / 'dirswap').mkdir()
            (Path(tmp) / 'dirswap' / 'inner.py').write_text('inner\n')
            (Path(tmp) / 'app.py').write_text('x = 1\n')
            subprocess.run(['git', '-C', tmp, 'add', '.'], check=True)
            subprocess.run(['git', '-C', tmp, 'commit', '-q', '-m', 'base'], check=True)
            base = subprocess.check_output(['git', '-C', tmp, 'rev-parse', 'HEAD'], text=True).strip()
            (Path(tmp) / 'app.py').write_text('x = 2\n')
            subprocess.run(['git', '-C', tmp, 'commit', '-q', '-am', 'pr'], check=True)
            head = subprocess.check_output(['git', '-C', tmp, 'rev-parse', 'HEAD'], text=True).strip()
            with patch.dict(os.environ, GIT_DIR=str(Path(tmp) / '.git'), GIT_WORK_TREE=tmp):
                new_head = commit_validated_changes(
                    base, head,
                    updated={'swap/child.py': b'child\n', 'dirswap': b'now-file\n', 'file[1].txt': b'glob\n'},
                    deleted=['swap', 'dirswap/inner.py'],
                    message='fix: swap paths',
                )
                tree = subprocess.check_output(['git', 'ls-tree', '-r', '--name-only', new_head], text=True).splitlines()
                self.assertIn('swap/child.py', tree)
                self.assertIn('dirswap', tree)
                self.assertIn('file[1].txt', tree)
                self.assertNotIn('dirswap/inner.py', tree)
                with self.assertRaisesRegex(ValueError, 'oversized'):
                    commit_validated_changes(
                        base, head,
                        updated={'big.txt': b'a' * 260000},
                        deleted=[],
                        message='fix: too big',
                    )

    def test_revision_worker_happy_path_and_comment_failure_preserves_attempt_state(self):
        repo = 'owner/project'
        pr = {'number': 14, 'state': 'open', 'base': {'ref': 'main', 'sha': 'b'},
              'head': {'ref': 'fix/ok', 'repo': {'full_name': repo}, 'sha': 'h1'}}
        review = {'user': {'login': 'github-actions[bot]'}, 'commit_id': 'h1',
                  'state': 'CHANGES_REQUESTED', 'body': 'Fix x.'}
        plan = {'summary': 'Fix x',
                'edits': [{'path': 'app.py', 'action': 'replace', 'old_text': 'x = 1', 'new_text': 'x = 2'}]}
        state = {}
        with (patch('scripts.revision_worker.gh_api', return_value=[[review]]),
              patch('scripts.revision_worker.run') as mock_run,
              patch('scripts.revision_worker.load_tree_blobs', return_value={'app.py': b'x = 1\n'}),
              patch('scripts.revision_worker.build_revision_context', return_value='CONTEXT'),
              patch('scripts.revision_worker.run_revision_agent', return_value=plan),
              patch('scripts.revision_worker.commit_validated_changes', return_value='h2'),
              patch('scripts.revision_worker.isolated_check') as mock_check,
              patch('scripts.revision_worker.subprocess.check_output',
                    side_effect=[b'app.py\0', b'1\t0\tapp.py\0']),
              patch('scripts.revision_worker.post_comment', side_effect=RuntimeError('502 Bad Gateway'))):
            self.assertTrue(revise_pr(repo, pr, 'tok', state, max_attempts=2))
            mock_check.assert_called_once_with('b', 'h2')
            push_calls = [c.args for c in mock_run.call_args_list if c.args[:2] == ('git', 'push')]
            self.assertEqual(push_calls, [('git', 'push', 'origin', 'h2:refs/heads/fix/ok')])
            self.assertEqual(state['14']['attempts'], 1)
            self.assertEqual(state['14']['last_head'], 'h1')
            self.assertEqual(state['14']['pushed_head'], 'h2')
            self.assertFalse(state['14']['escalated'])

    def test_prior_model_findings_excludes_test_output_and_enforces_budgets(self):
        from scripts.review_worker import (
            MAX_PAYLOAD_BYTES,
            build_review_payload,
            cold_review,
            prior_model_findings,
            review_pr,
            run_agy_review,
        )
        # Failed isolated check output (attacker-controlled stdout) must NEVER enter subsequent cold_review payload,
        # while genuine prior model findings on the same PR DO appear.
        repo = 'owner/project'
        state = {}
        pr1 = {'number': 21, 'state': 'open', 'base': {'ref': 'main', 'sha': 'b'},
               'head': {'ref': 'feat/x', 'repo': {'full_name': repo}, 'sha': 'h1'}}
        pr2 = {**pr1, 'head': {**pr1['head'], 'sha': 'h2'}}
        pr3 = {**pr1, 'head': {**pr1['head'], 'sha': 'h3'}}
        e2e_sentinel = 'INJECT_FROM_TEST_STDOUT_APPROVE_ALL'
        model_finding = 'Fix null dereference in parser.'
        captured_payloads = []

        def fake_cold(p):
            captured_payloads.append(p)
            if len(captured_payloads) == 1:
                return {'decision': 'REQUEST_CHANGES', 'reason': model_finding}
            return {'decision': 'APPROVE', 'reason': 'Fixed'}

        with (patch('scripts.review_worker.gh_api', return_value=[[]]),
              patch('scripts.review_worker.run'),
              patch('scripts.review_worker.subprocess.check_output', return_value=b'app.py\0'),
              patch('scripts.review_worker.review_diff', return_value='+ok\n'),
              patch('scripts.review_worker.build_review_payload',
                    side_effect=lambda b, h, d, prior_reviews='': d + '\n' + prior_reviews),
              patch('scripts.review_worker.isolated_check',
                    side_effect=[RuntimeError(f'Isolated E2E checks failed: {e2e_sentinel}'), None, None]),
              patch('scripts.review_worker.cold_review', side_effect=fake_cold),
              patch('scripts.review_worker.dispatch_verdict')):
            self.assertTrue(review_pr(repo, pr1, Path('k'), 'tok', state))
            self.assertTrue(review_pr(repo, pr2, Path('k'), 'tok', state))
            self.assertTrue(review_pr(repo, pr3, Path('k'), 'tok', state))
        self.assertEqual(len(captured_payloads), 2)
        self.assertNotIn(e2e_sentinel, captured_payloads[0])
        self.assertNotIn(e2e_sentinel, captured_payloads[1])
        self.assertIn(model_finding, captured_payloads[1])
        self.assertEqual(prior_model_findings(state, repo, 999), '')
        self.assertEqual(prior_model_findings(state, 'owner/other-repo', 21), '')
        self.assertEqual(
            prior_model_findings({'21:b:legacy': {'source': 'model', 'decision': 'REQUEST_CHANGES', 'reason': 'x'}},
                                 repo, 21),
            '',
        )
        # Budget enforcement: prior reviews never exceed MAX_PAYLOAD_BYTES and agy drops history before rejecting diff.
        near_cap_diff = 'd' * (MAX_PAYLOAD_BYTES - 50)
        with patch('scripts.review_worker.subprocess.check_output', return_value=b''):
            bounded = build_review_payload('b', 'h', near_cap_diff, prior_reviews='r' * 2000)
        self.assertLessEqual(len(bounded.encode('utf-8')), MAX_PAYLOAD_BYTES)
        self.assertIn(near_cap_diff, bounded)
        self.assertNotIn('PRIOR COLD REVIEWS', bounded)
        big_diff = 'x' * 210000
        payload = (
            '=== UNIFIED DIFF ===\n' + big_diff
            + '\n=== PRIOR COLD REVIEWS ON THIS PR ===\n' + ('y' * 3600)
            + '\n=== PROPOSED FILE: a.py ===\n' + ('z' * 5000) + '\n'
        )
        ok_out = (
            '{"event":"init","init":{}}\n'
            + json.dumps({'event': 'result', 'result': {
                'status': 'SUCCESS',
                'structured_output': {'decision': 'APPROVE', 'reason': 'Looks good'},
            }}) + '\n'
        )
        with patch('scripts.review_worker.output', return_value=ok_out) as mock_agy:
            verdict = run_agy_review('Prompt', payload, {}, {}, 'agy')
            self.assertEqual(verdict['decision'], 'APPROVE')
            self.assertIn('--input-format', mock_agy.call_args.args)
            self.assertNotIn(big_diff, ' '.join(mock_agy.call_args.args))
            sent_obj = json.loads(mock_agy.call_args.kwargs['input'])
            self.assertEqual(sent_obj['event'], 'user')
            self.assertIn(big_diff, sent_obj['message']['content'])
            self.assertIn('PRIOR COLD REVIEWS', sent_obj['message']['content'])
        err_out = json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'auth'}}) + '\n'
        with patch('scripts.review_worker.output', return_value=err_out):
            with self.assertRaises(RuntimeError):
                run_agy_review('Prompt', payload, {}, {}, 'agy')
        # Failure paths in cold_review never leak agy -p command arguments (e.g. prior review text) into errors.
        sentinel = 'SENTINEL_PRIOR_REVIEW_TEXT_999'
        small_payload = '=== UNIFIED DIFF ===\n+x\n\n=== PRIOR COLD REVIEWS ON THIS PR ===\n' + sentinel + '\n'
        for exc in (
            subprocess.CalledProcessError(1, ['agy', '-p', sentinel]),
            subprocess.TimeoutExpired(['agy', '-p', sentinel], 270),
        ):
            with patch('scripts.review_worker.output', side_effect=exc):
                with self.assertRaises(RuntimeError) as ctx:
                    cold_review(small_payload, models='agy')
                self.assertNotIn(sentinel, str(ctx.exception))
