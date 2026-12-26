import base64
import errno
import ftplib
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from scripts.brief_healer import (
    AGY_DENY_SETTINGS as HEALER_AGY_DENY_SETTINGS,
    EXTRACT_CONFIG_SCRIPT,
    REPLAY_SCRIPT,
    apply_structured_edits as healer_apply_edits,
    build_healer_context,
    canonical_url,
    commit_healer_changes,
    extract_feed_article_links,
    has_open_healer_pr,
    heal_from_health,
    heal_once,
    run_healer_agent,
    run_offline_docker,
    trusted_fetch_bom_products,
    trusted_fetch_public_url,
    update_streaks,
    validate_config_invariants,
    verify_healed_commit,
)
from scripts.publish import publish, validate, verify
from scripts.review_worker import (
    AGY_DENY_SETTINGS,
    build_review_payload,
    cold_review,
    has_existing_verdict,
    needs_workflow_clearance,
    review_once,
    review_pr,
    suite_e2e_status,
)
from scripts.revision_worker import (
    AGY_DENY_SETTINGS as REVISION_AGY_DENY_SETTINGS,
    apply_structured_edits,
    build_docker_image as revision_build_docker_image,
    commit_validated_changes,
    has_trusted_changes,
    load_tree_blobs,
    revise_once,
    revise_pr,
    run_revision_agent,
    snapshot,
)
from scripts.submit import require_text, require_workflow_clearance, tested_push


H = 'scripts.brief_healer.'
RW = 'feed:long-reads:Rest of World'
ERW = 'extract:long-reads:Rest of World'


def hp(name, *args, **kwargs):
    return patch(H + name, *args, **kwargs)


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
                     'scripts/brief_healer.py', 'kindle-brief/pyproject.toml', 'kindle-brief/uv.lock'):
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

    def test_worker_dispatches_rejection_when_suite_e2e_fails_and_waits_when_pending(self):
        repo = 'owner/project'
        pr = {'number': 7, 'state': 'open', 'base': {'ref': 'main', 'sha': 'b'},
              'head': {'repo': {'full_name': repo}, 'sha': 'h'}}
        # Direct unit checks on suite_e2e_status (filtering app, head_sha, latest id, cancelled/pending).
        with patch('scripts.review_worker.gh_api', return_value={'check_runs': [
            {'id': 1, 'name': 'Suite E2E', 'app': {'slug': 'third-party'}, 'head_sha': 'h',
             'status': 'completed', 'conclusion': 'success'},
            {'id': 2, 'name': 'Suite E2E', 'app': {'slug': 'github-actions'}, 'head_sha': 'other',
             'status': 'completed', 'conclusion': 'success'},
        ]}):
            self.assertEqual(suite_e2e_status(repo, 'h', 'tok'), ('pending', ''))
        with patch('scripts.review_worker.gh_api', return_value={'check_runs': [
            {'id': 10, 'name': 'Suite E2E', 'app': {'slug': 'github-actions'}, 'head_sha': 'h',
             'status': 'completed', 'conclusion': 'failure'},
            {'id': 11, 'name': 'Suite E2E', 'app': {'slug': 'github-actions'}, 'head_sha': 'h',
             'status': 'completed', 'conclusion': 'success'},
        ]}):
            self.assertEqual(suite_e2e_status(repo, 'h', 'tok'), ('success', ''))
        with patch('scripts.review_worker.gh_api', return_value={'check_runs': [
            {'id': 12, 'name': 'Suite E2E', 'app': {'slug': 'github-actions'}, 'head_sha': 'h',
             'status': 'completed', 'conclusion': 'cancelled'},
        ]}):
            self.assertEqual(suite_e2e_status(repo, 'h', 'tok'), ('pending', ''))
        # Pending Suite E2E skips without calling cold_review or dispatching a verdict.
        state = {}
        clearance = subprocess.CompletedProcess([], 1, stdout='', stderr='')
        with (patch('scripts.review_worker.gh_api', return_value=[[]]),
              patch('scripts.review_worker.ensure_base_commit'),
              patch('scripts.review_worker.run'),
              patch('scripts.review_worker.subprocess.check_output', return_value=b'app.py\0'),
              patch('scripts.review_worker.subprocess.run', return_value=clearance),
              patch('scripts.review_worker.review_diff', return_value='diff --git a/a b/a'),
              patch('scripts.review_worker.build_review_payload', return_value='payload'),
              patch('scripts.review_worker.suite_e2e_status', return_value=('pending', '')),
              patch('scripts.review_worker.cold_review') as cold,
              patch('scripts.review_worker.dispatch_verdict') as dispatch):
            self.assertFalse(review_pr(repo, pr, Path('key'), 'tok', state))
            cold.assert_not_called()
            dispatch.assert_not_called()
            self.assertEqual(state, {})
        # Failed Suite E2E dispatches REQUEST_CHANGES without calling cold_review.
        with (patch('scripts.review_worker.gh_api', return_value=[[]]),
              patch('scripts.review_worker.ensure_base_commit'),
              patch('scripts.review_worker.run'),
              patch('scripts.review_worker.subprocess.check_output', return_value=b'app.py\0'),
              patch('scripts.review_worker.subprocess.run', return_value=clearance),
              patch('scripts.review_worker.review_diff', return_value='diff --git a/a b/a'),
              patch('scripts.review_worker.build_review_payload', return_value='payload'),
              patch('scripts.review_worker.suite_e2e_status',
                    return_value=('failure', "GitHub Actions 'Suite E2E' failed (conclusion: failure).")),
              patch('scripts.review_worker.cold_review') as cold,
              patch('scripts.review_worker.dispatch_verdict') as dispatch):
            self.assertTrue(review_pr(repo, pr, Path('key'), 'tok', state))
            cold.assert_not_called()
            dispatch.assert_called_once()
            verdict = dispatch.call_args.args[4]
            self.assertEqual(verdict['decision'], 'REQUEST_CHANGES')
            self.assertIn('Suite E2E', verdict['reason'])
            self.assertIn('7:b:h', state)
        # Idle polls with zero open PRs perform zero git fetches in both review_once and revise_once.
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / 'state.json'
            with (patch('scripts.review_worker.gh_api', return_value=[]),
                  patch('scripts.review_worker.run') as rev_run):
                review_once(repo, Path('key'), 'tok', sp)
                rev_run.assert_not_called()
            with (patch('scripts.revision_worker.gh_api', return_value=[]),
                  patch('scripts.revision_worker.run') as rvs_run):
                revise_once(repo, 'tok', sp)
                rvs_run.assert_not_called()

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
              patch('scripts.review_worker.ensure_base_commit'),
              patch('scripts.review_worker.run'),
              patch('scripts.review_worker.subprocess.check_output', return_value=b'scripts/review_worker.py\0'),
              patch('scripts.review_worker.subprocess.run', return_value=clearance),
              patch('scripts.review_worker.suite_e2e_status') as check,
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
              patch('scripts.review_worker.ensure_base_commit'),
              patch('scripts.review_worker.run'),
              patch('scripts.review_worker.subprocess.check_output', return_value=b'app.py\0'),
              patch('scripts.review_worker.subprocess.run', return_value=clearance),
              patch('scripts.review_worker.review_diff', return_value='diff --git a/a b/a'),
              patch('scripts.review_worker.build_review_payload', return_value='payload'),
              patch('scripts.review_worker.suite_e2e_status',
                    return_value=('failure', "GitHub Actions 'Suite E2E' failed (conclusion: timed_out).")),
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
        # Verify the actual checks.yml Docker staging step stages regular blobs and rejects symlinked build inputs.
        import yaml
        wf = yaml.safe_load((Path(__file__).resolve().parents[1] / '.github/workflows/checks.yml').read_text())
        stage_step = next(s for s in wf['jobs']['suite']['steps'] if s.get('name') == 'Stage minimal Docker build context')
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, out_ok, out_bad = Path(tmp) / 'repo', Path(tmp) / 'ok', Path(tmp) / 'bad'
            repo_dir.mkdir()
            subprocess.run(['git', 'init', '-q', str(repo_dir)], check=True)
            subprocess.run(['git', '-C', str(repo_dir), 'config', 'user.name', 'Test'], check=True)
            subprocess.run(['git', '-C', str(repo_dir), 'config', 'user.email', 'test@example.org'], check=True)
            (repo_dir / 'scripts').mkdir()
            (repo_dir / 'kindle-brief').mkdir()
            (repo_dir / 'scripts/checks.Dockerfile').write_text('FROM scratch\n')
            (repo_dir / 'kindle-brief/pyproject.toml').write_text('[project]\nname="x"\n')
            (repo_dir / 'kindle-brief/uv.lock').write_text('version = 1\n')
            subprocess.run(['git', '-C', str(repo_dir), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(repo_dir), 'commit', '-q', '-m', 'regular'], check=True)
            res_ok = subprocess.run(
                ['sh', '-ec', stage_step['run']],
                cwd=repo_dir, env={**os.environ, 'CHECKS_CTX_DIR': str(out_ok)},
                capture_output=True, text=True,
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            self.assertEqual((out_ok / 'kindle-brief/pyproject.toml').read_text(), '[project]\nname="x"\n')
            # Replace pyproject.toml with a symlink to /etc/passwd: staging must fail closed before Buildx.
            (repo_dir / 'kindle-brief/pyproject.toml').unlink()
            (repo_dir / 'kindle-brief/pyproject.toml').symlink_to('/etc/passwd')
            subprocess.run(['git', '-C', str(repo_dir), 'add', 'kindle-brief/pyproject.toml'], check=True)
            subprocess.run(['git', '-C', str(repo_dir), 'commit', '-q', '-m', 'symlink'], check=True)
            res_bad = subprocess.run(
                ['sh', '-ec', stage_step['run']],
                cwd=repo_dir, env={**os.environ, 'CHECKS_CTX_DIR': str(out_bad)},
                capture_output=True, text=True,
            )
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertIn('non-regular', res_bad.stderr)
            self.assertFalse((out_bad / 'kindle-brief/pyproject.toml').exists())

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

        with (patch('scripts.revision_worker.subprocess.run', side_effect=fake_run) as mock_run):
            plan = run_revision_agent('DIFF_CONTEXT', '@owner fix x', models='primary/model,agy')
            self.assertEqual(plan['edits'][0]['path'], 'app.py')
            self.assertEqual(seen_cwd_entries, [[], []])
            omp_args = mock_run.call_args_list[0].args[0]
            agy_args = mock_run.call_args_list[1].args[0]
            self.assertIn('--no-tools', omp_args)
            self.assertIn('--settings', agy_args)
            self.assertIn(REVISION_AGY_DENY_SETTINGS, agy_args)
            self.assertIn('--input-format', agy_args)
            self.assertIn('--json-schema', agy_args)
            sent_msg = json.loads(mock_run.call_args_list[1].kwargs['input'])
            self.assertEqual(sent_msg['event'], 'user')
            self.assertIn('DIFF_CONTEXT', sent_msg['message']['content'])
        # Cached content-addressed VPS Docker image avoids rebuilding when tag already exists.
        with (patch('scripts.revision_worker.subprocess.check_output', return_value=b'100644 blob abc\tDockerfile\0'),
              patch('scripts.revision_worker.subprocess.run',
                    return_value=subprocess.CompletedProcess(['docker'], 0, stdout='sha256:cached\n', stderr='')),
              patch('scripts.revision_worker.output') as mock_build):
            tag = revision_build_docker_image('base')
            self.assertTrue(tag.startswith('kindle-suite-checks:'))
            mock_build.assert_not_called()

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
              patch('scripts.review_worker.ensure_base_commit'),
              patch('scripts.review_worker.run'),
              patch('scripts.review_worker.subprocess.check_output', return_value=b'app.py\0'),
              patch('scripts.review_worker.review_diff', return_value='+ok\n'),
              patch('scripts.review_worker.build_review_payload',
                    side_effect=lambda b, h, d, prior_reviews='': d + '\n' + prior_reviews),
              patch('scripts.review_worker.suite_e2e_status',
                    side_effect=[('failure', f'Suite E2E failed: {e2e_sentinel}'), ('success', ''), ('success', '')]),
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

    def test_brief_healer_streaks_dedupe_and_delivery_privacy(self):
        state = {}
        day1 = {'timestamp': '2026-12-25T19:00:00Z', 'ok': True,
                'failures': [{'key': RW, 'kind': 'feed',
                              'source': 'Rest of World', 'section': 'long-reads',
                              'error_class': 'HTTPStatusError', 'status_code': 403,
                              'url': 'https://user:secretpass@restofworld.org/feed?token=TOPSECRET',
                              'error': '403 for https://user:secretpass@restofworld.org/feed?token=TOPSECRET'}]}
        actionable, changed = update_streaks(day1, state, min_streak=2, now=1000)
        self.assertTrue(changed)
        self.assertEqual(actionable, [])
        self.assertEqual(state['streaks'][RW], 1)
        actionable_dup, changed_dup = update_streaks(day1, state, min_streak=2, now=1060)
        self.assertFalse(changed_dup)
        self.assertEqual(actionable_dup, [])
        # Failed dry_run does not trigger healing; healthy dry_run between failed prod runs does not reset streak.
        dry_fail = {'timestamp': '2026-12-25T20:00:00Z', 'ok': False, 'dry_run': True, 'failures': [],
                    'fatal_error': {'key': 'build:fatal', 'kind': 'build', 'source': 'kindle-brief',
                                    'error_class': 'ValueError'}}
        self.assertEqual(update_streaks(dry_fail, state, min_streak=2, now=1100), ([], False))
        dry_ok = {'timestamp': '2026-12-25T21:00:00Z', 'ok': True, 'dry_run': True, 'failures': []}
        self.assertEqual(update_streaks(dry_ok, state, min_streak=2, now=1200), ([], False))
        self.assertEqual(state['streaks'][RW], 1)
        day2 = {**day1, 'timestamp': '2026-12-26T19:00:00Z'}
        actionable2, _ = update_streaks(day2, state, min_streak=2, now=2000)
        self.assertEqual([item['key'] for item in actionable2], [RW])
        ctx = build_healer_context(
            {'kindle-brief/sources.yaml': (
                b'title: Brief\n'
                b'# comment secret should be dropped: https://u:COMMENTPASS@x.test/r\n'
                b'url1: "https://user:ba\'sepass@private.test/rss?api\\x2dkey=ESCSECRET&access_key=ACCKEY&lang=en"\n'
                b'url2: >-\n'
                b'  https://private.test/rss?\n'
                b'  token=FOLDSECRET\n'
                b'unrelated_private: "https://feeds.private.test/sub-secret-999/feed?access=OPAQUE123"\n'
            )},
            actionable2,
        )
        for secret in ('secretpass', 'TOPSECRET', "ba'sepass", 'sepass', 'ESCSECRET',
                       'ACCKEY', 'FOLDSECRET', 'COMMENTPASS', 'sub-secret-999', 'OPAQUE123'):
            self.assertNotIn(secret, ctx)
        self.assertIn('https://feeds.private.test/<redacted>', ctx)
        self.assertIn('status_code=403', ctx)

        # Build errors follow min_streak (1-off recovers without firing; 2 consecutive trigger).
        b_state = {}
        b1 = {'timestamp': '2026-12-25T19:00:00Z', 'ok': False, 'failures': [],
              'fatal_error': {'key': 'build:fatal', 'kind': 'build', 'source': 'kindle-brief', 'error_class': 'OSError'}}
        self.assertEqual(update_streaks(b1, b_state, min_streak=2, now=100)[0], [])
        self.assertEqual(b_state['streaks']['build:fatal'], 1)
        b_ok = {'timestamp': '2026-12-26T19:00:00Z', 'ok': True, 'failures': [], 'fatal_error': None}
        self.assertEqual(update_streaks(b_ok, b_state, min_streak=2, now=200)[0], [])
        self.assertEqual(b_state['streaks'], {})
        b2 = {**b1, 'timestamp': '2026-12-27T19:00:00Z'}
        b3 = {**b1, 'timestamp': '2026-12-28T19:00:00Z'}
        self.assertEqual(update_streaks(b2, b_state, min_streak=2, now=300)[0], [])
        self.assertEqual([i['key'] for i in update_streaks(b3, b_state, min_streak=2, now=400)[0]], ['build:fatal'])
        day3 = {'timestamp': '2026-12-27T19:00:00Z', 'ok': True, 'failures': []}
        actionable3, _ = update_streaks(day3, state, min_streak=2, now=3000)
        self.assertEqual(actionable3, [])
        self.assertEqual(state['streaks'], {})

        # Feed names with '@', repeated spaces, or >120 chars keep exact internal keys while rendered text is bounded.
        long_key = 'feed:local:@Wire  ' + ('X  ' * 45)
        at_state = {'streaks': {long_key: 1}, 'cooldowns': {}, 'last_timestamp': '2026-12-25T19:00:00Z'}
        at_day2 = {'timestamp': '2026-12-26T19:00:00Z', 'ok': True,
                   'failures': [{'key': long_key, 'kind': 'feed', 'source': '@Wire  Feed',
                                 'section': 'local', 'error_class': 'HTTPStatusError', 'status_code': 403}]}
        at_actionable, _ = update_streaks(at_day2, at_state, min_streak=2, now=5000)
        self.assertEqual([item['key'] for item in at_actionable], [long_key])
        at_ctx = build_healer_context({'kindle-brief/sources.yaml': b'title: Brief\n'}, at_actionable)
        self.assertNotIn('@Wire', at_ctx)
        self.assertIn('at-Wire', at_ctx)
        at_state['cooldowns'][long_key] = 5000
        at_day3 = {**at_day2, 'timestamp': '2026-12-27T19:00:00Z'}
        at_within_cd, _ = update_streaks(at_day3, at_state, min_streak=2, cooldown_seconds=86400, now=5100)
        self.assertEqual(at_within_cd, [])

        # SMTP delivery errors retry pending_alerts on transient GitHub failure and only set cooldown on success.
        smtp_state = {}
        smtp_health = {'timestamp': '2026-12-28T19:00:00Z', 'ok': False, 'failures': [],
                       'fatal_error': {'key': 'delivery:smtp', 'kind': 'delivery', 'source': 'smtp',
                                       'error_class': 'SMTPRecipientsRefused', 'status_code': 550,
                                       'error': 'Refused secret-reader@kindle.com'}}
        with (hp('gh_api', side_effect=[RuntimeError('502'), {'number': 9}]) as api,
              hp('run_healer_agent') as agent):
            self.assertTrue(heal_from_health('owner/project', smtp_health, 'tok', smtp_state, now=4000))
            agent.assert_not_called()
            self.assertEqual(len(smtp_state['pending_alerts']), 1)
            self.assertNotIn('delivery:smtp', smtp_state['cooldowns'])
            # Second poll with SAME timestamp flushes pending alert, sets cooldown, and never calls AI.
            self.assertTrue(heal_from_health('owner/project', smtp_health, 'tok', smtp_state, now=4060))
            agent.assert_not_called()
            self.assertEqual(smtp_state['pending_alerts'], [])
            self.assertEqual(smtp_state['cooldowns']['delivery:smtp'], 4060)
            issue_body = api.call_args.kwargs['fields']['body']
            self.assertIn('@owner', issue_body)
            self.assertIn('SMTPRecipientsRefused', issue_body)
            self.assertNotIn('secret-reader@kindle.com', issue_body)
        # Unexpected text in SMTP error_class/key/source/host/section never reaches GitHub issues or pending_alerts.
        bad_smtp_state = {}
        bad_smtp_health = {'timestamp': '2026-12-29T19:00:00Z', 'ok': False, 'failures': [],
                           'fatal_error': {'key': 'delivery:LEAK_KEY', 'kind': 'delivery',
                                           'source': 'LEAK_SOURCE', 'host': 'LEAK_HOST', 'section': 'LEAK_SEC',
                                           'error_class': 'LEAK_CLASS_secret@kindle.com', 'status_code': 550}}
        with (hp('gh_api', side_effect=RuntimeError('502')),
              hp('run_healer_agent') as agent):
            self.assertTrue(heal_from_health('owner/project', bad_smtp_health, 'tok', bad_smtp_state, now=4100))
            agent.assert_not_called()
            pending_body = bad_smtp_state['pending_alerts'][0]['body']
            self.assertIn('error_class=SMTPError', pending_body)
            for leaked in ('LEAK_KEY', 'LEAK_SOURCE', 'LEAK_HOST', 'LEAK_SEC', 'LEAK_CLASS', 'secret@kindle.com'):
                self.assertNotIn(leaked, pending_body)

    def test_brief_healer_egress_policy_path_allowlist_and_toolless_agent(self):
        # Trusted public-IP egress policy blocks host/private/metadata/credential/tokenized URLs before DNS.
        with hp('resolve_public_ips') as mock_dns:
            for tok_url in ('https://attacker.test/rss?api_key=BASETOKEN',
                            'https://attacker.test/rss?api-key=DASHKEY',
                            'https://attacker.test/rss?access_key=ACCKEY'):
                with self.assertRaisesRegex(ValueError, 'sensitive query'):
                    trusted_fetch_public_url(tok_url)
            mock_dns.assert_not_called()
        for bad_url in ('http://127.0.0.1/feed', 'http://169.254.169.254/latest/meta-data/',
                        'http://172.17.0.1:8080/', 'http://10.0.0.1/', 'http://100.64.0.1/',
                        'http://[::1]/', 'file:///etc/passwd', 'https://u:p@example.com/feed',
                        'https://example.com/feed?token=SECRET'):
            with self.subTest(bad_url=bad_url), self.assertRaises(ValueError):
                trusted_fetch_public_url(bad_url)
        fake_redirect = type('R', (), {'status': 302, 'getheader': lambda self, k: 'http://127.0.0.1/secret'})()
        FakeConn = type('FakeConn', (), {
            '__init__': lambda self, *a, **kw: None, 'request': lambda self, *a, **kw: None,
            'getresponse': lambda self: fake_redirect, 'close': lambda self: None,
        })
        with (hp('resolve_public_ips', side_effect=[['93.184.216.34'], ValueError('Blocked non-public')]),
              hp('_PinnedHTTPSConnection', FakeConn)):
            with self.assertRaisesRegex(ValueError, 'Blocked non-public'):
                trusted_fetch_public_url('https://example.com/feed')

        # Candidate Docker runs always enforce --network=none, --cap-drop=ALL, cap output, and clean up containers.
        with (tempfile.TemporaryFile() as arch,
              hp('subprocess.run', return_value=subprocess.CompletedProcess(['docker'], 0)) as mock_docker):
            run_offline_docker('img', arch, cmd=['true'])
            docker_args = mock_docker.call_args_list[0].args[0]
            self.assertIn('--network=none', docker_args)
            self.assertIn('--cap-drop=ALL', docker_args)
            self.assertEqual(mock_docker.call_args_list[0].kwargs['stdout'], subprocess.DEVNULL)
        with tempfile.TemporaryFile() as arch, hp('subprocess.run', return_value=subprocess.CompletedProcess(['docker'], 1)):
            with self.assertRaisesRegex(RuntimeError, 'exit 1'):
                run_offline_docker('img', arch, cmd=['false'], stage='replay')
        # Oversized streamed stdout aborts cleanly and always runs docker rm -f.
        real_popen = subprocess.Popen
        with (tempfile.TemporaryFile() as arch,
              hp('subprocess.run') as mock_rm,
              hp('subprocess.Popen', side_effect=lambda *a, **kw: real_popen(
                  [sys.executable, '-c', 'import sys; sys.stdout.buffer.write(b"x" * 2048)'],
                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))):
            with self.assertRaisesRegex(RuntimeError, 'size limit'):
                run_offline_docker('img', arch, cmd=['cat'], stage='replay', capture_stdout=True, max_stdout_bytes=64)
            self.assertTrue(any(c.args[0][:3] == ['docker', 'rm', '-f'] for c in mock_rm.call_args_list))

        # Oversized BOM FTP transfer aborts inside retrbinary callback before buffering entire stream.
        big_ftp = type('BigFTP', (), {
            'chunks': 0, '__enter__': lambda self: self, '__exit__': lambda self, *a: False,
            'connect': lambda self, ip, port: None, 'login': lambda self: None, 'close': lambda self: None,
            'retrbinary': lambda self, cmd, cb: [setattr(self, 'chunks', self.chunks + 1) or cb(b'A' * 64) for _ in range(10)],
        })()
        with hp('resolve_public_ips', return_value=['93.184.216.34']), hp('ftplib.FTP', return_value=big_ftp):
            with self.assertRaisesRegex(ValueError, 'exceeded maximum size'):
                trusted_fetch_bom_products(max_bytes=100)
            self.assertEqual(big_ftp.chunks, 2)

        # Semicolon path parameters are preserved in canonical_url (no fixture collision).
        self.assertNotEqual(
            canonical_url('https://example.com/rss;edition=au'),
            canonical_url('https://example.com/rss'),
        )
        self.assertTrue(canonical_url('https://example.com/rss;edition=au').endswith('/rss;edition=au'))

        # Fork PRs named fix/brief-* must NOT suppress healing; only same-repo PRs do.
        fork_pr = {'state': 'open', 'head': {'ref': 'fix/brief-spoof', 'repo': {'full_name': 'attacker/project'}}}
        same_pr = {'state': 'open', 'head': {'ref': 'fix/brief-real', 'repo': {'full_name': 'owner/project'}}}
        self.assertFalse(has_open_healer_pr([fork_pr], 'owner/project'))
        self.assertTrue(has_open_healer_pr([fork_pr, same_pr], 'owner/project'))

        # Real local HTTP/1.1 server trickling a fixed-length body aborts at wall-clock deadline without hanging.
        stop_srv = threading.Event()

        class TrickleHandler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *args):
                pass
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', '2000')
                self.end_headers()
                for _ in range(200):
                    if stop_srv.is_set():
                        break
                    try:
                        self.wfile.write(b'abcdefghij')
                        self.wfile.flush()
                    except OSError:
                        break
                    stop_srv.wait(0.05)

        srv = ThreadingHTTPServer(('127.0.0.1', 0), TrickleHandler)
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        try:
            port = srv.server_address[1]
            started = time.monotonic()
            with hp('resolve_public_ips', return_value=['127.0.0.1']):
                with self.assertRaisesRegex(RuntimeError, 'wall-clock deadline'):
                    trusted_fetch_public_url(f'http://trickle.test:{port}/feed', timeout=5, total_timeout=0.25)
            self.assertLess(time.monotonic() - started, 1.5)
        finally:
            stop_srv.set()
            srv.shutdown()
            srv.server_close()

        baseline = {'kindle-brief/sources.yaml': b'title: Brief\n', 'kindle-brief/brief/fetch.py': b'x = 1\n'}
        updated, deleted = healer_apply_edits(baseline, [
            {'path': 'kindle-brief/sources.yaml', 'action': 'replace', 'old_text': 'Brief', 'new_text': 'Daily'},
        ])
        self.assertEqual(updated, {'kindle-brief/sources.yaml': b'title: Daily\n'})
        self.assertEqual(deleted, [])
        with self.assertRaisesRegex(ValueError, 'redaction marker'):
            healer_apply_edits(baseline, [
                {'path': 'kindle-brief/sources.yaml', 'action': 'write', 'old_text': '',
                 'new_text': 'url: "https://feeds.private.test/<redacted>"\n'},
            ])
        with self.assertRaisesRegex(ValueError, 'production kindle-brief files'):
            healer_apply_edits({**baseline, 'tests/test_suite.py': b'x = 1\n'}, [
                {'path': 'tests/test_suite.py', 'action': 'replace', 'old_text': 'x = 1', 'new_text': 'x = 2'},
            ])
        for bad_path in ('app.py', 'scripts/brief_healer.py', 'kindle-brief/brief/deliver.py',
                         'kindle-brief/brief/cli.py', 'kindle-brief/pyproject.toml',
                         'kindle-brief/uv.lock', 'kindle-brief/.env', 'kindle-brief/state.json',
                         '.github/workflows/checks.yml', '.gemini/settings.json', '../escape.py'):
            with self.assertRaises(ValueError):
                healer_apply_edits(baseline, [
                    {'path': bad_path, 'action': 'write', 'old_text': '', 'new_text': 'bad\n'},
                ])
        good = json.dumps({'status': 'SUCCESS', 'structured_output': {
            'fixable': True, 'summary': 'Use fallback feed', 'pr_title': 'fix(brief): replace 403 feed',
            'replacements': [{'old_key': RW, 'new_key': 'feed:long-reads:Rest of World Alt'}],
            'feed_url_updates': [{'key': 'feed:long-reads:Rest of World Alt',
                                  'url': 'https://fixed.example/rss.xml'}],
            'sources_updates': {
                'weather_provider': 'open-meteo',
                'feed_options': [
                    {'key': 'feed:long-reads:Rest of World Alt', 'field': 'url_contains', 'value': ''},
                    {'key': 'feed:long-reads:Rest of World Alt', 'field': 'max_age_hours', 'value': '72'},
                    {'key': 'feed:long-reads:Rest of World Alt', 'field': 'max_items', 'value': '3'},
                    {'key': 'feed:long-reads:Rest of World Alt', 'field': 'stop_before_heading', 'value': 'Related'},
                ],
            },
            'edits': [],
        }})
        with hp('subprocess.run',
                   return_value=subprocess.CompletedProcess(['agy'], 0, stdout=good, stderr='')) as mock_run:
            plan = run_healer_agent('CONTEXT', models='agy')
            self.assertTrue(plan['fixable'])
            self.assertEqual(plan['feed_url_updates'], [
                {'key': 'feed:long-reads:Rest of World Alt', 'url': 'https://fixed.example/rss.xml'},
            ])
            args = mock_run.call_args.args[0]
            self.assertIn('--settings', args)
            self.assertIn(HEALER_AGY_DENY_SETTINGS, args)

        # Structured sources.yaml updates (replacements, feed_url_updates, weather_provider, feed_options)
        # work cleanly end-to-end from parse_healer_json/run_healer_agent output through apply_structured_edits
        # (testing idempotent validation of cleared None and int options) AND Docker UPDATE_FEED_URLS_SCRIPT.
        yaml_base = {
            'kindle-brief/sources.yaml': (
                'title: Brief\n'
                'weather:\n  enabled: true\n  provider: bom\n  location_name: Redcliffe\n'
                '  bom_area: QLD_PT148\n  latitude: -27.2\n  longitude: 153.1\n  timezone: UTC\n'
                'sections:\n'
                '  - id: "long-reads"\n    title: "Long Reads"\n    mode: "full_web"\n'
                '    feeds:\n'
                '      - name: "Rest of World"\n'
                '        url: "https://a.test/secret-sub/rss?access=OPAQUE99"\n'
                '        url_contains: "/old/"\n'
                '        max_items: 2\n'
            ).encode('utf-8'),
            'kindle-brief/brief/fetch.py': (
                'W_URL = "https://api.open-meteo.com/v1/forecast"\n'
                'M_URL = "https://marine-api.open-meteo.com/v1/marine"\n'
                'CRED = "https://u:SECRET99@api.example.test/v1?api_key=TOK99"\n'
            ).encode('utf-8'),
        }
        ctx_struct = build_healer_context(yaml_base, [
            {'key': RW, 'kind': 'feed', 'source': 'Rest of World', 'section': 'long-reads',
             'error_class': 'HTTPStatusError', 'status_code': 403, 'streak': 2},
        ])
        self.assertIn('REDACTED JSON SNAPSHOT', ctx_struct)
        self.assertIn('https://api.open-meteo.com/v1/forecast', ctx_struct)
        self.assertIn('https://marine-api.open-meteo.com/v1/marine', ctx_struct)
        self.assertNotIn('SECRET99', ctx_struct)
        self.assertNotIn('TOK99', ctx_struct)
        self.assertNotIn('OPAQUE99', ctx_struct)
        upd_url, _ = healer_apply_edits(
            yaml_base,
            [{'path': 'kindle-brief/brief/fetch.py', 'action': 'replace',
              'old_text': 'W_URL = "https://api.open-meteo.com/v1/forecast"',
              'new_text': 'W_URL = "https://api.open-meteo.com/v1/forecast"  # ok'}],
            feed_url_updates=plan['feed_url_updates'],
            replacements=plan['replacements'],
            sources_updates=plan['sources_updates'],
        )
        new_yaml_txt = upd_url['kindle-brief/sources.yaml'].decode('utf-8')
        self.assertIn('Rest of World Alt', new_yaml_txt)
        self.assertIn('https://fixed.example/rss.xml', new_yaml_txt)
        self.assertIn('provider: open-meteo', new_yaml_txt)
        self.assertIn('max_age_hours: 72', new_yaml_txt)
        self.assertIn('max_items: 3', new_yaml_txt)
        self.assertIn('stop_before_heading: Related', new_yaml_txt)
        self.assertNotIn('url_contains', new_yaml_txt)
        self.assertNotIn('secret-sub', new_yaml_txt)
        self.assertNotIn('OPAQUE99', new_yaml_txt)
        # Verify the Docker-side UPDATE_FEED_URLS_SCRIPT produces the exact same structured result.
        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            (troot / 'sources.yaml').write_bytes(yaml_base['kindle-brief/sources.yaml'])
            spec_file = troot / '__healer_url_updates.json'
            spec_file.write_text(json.dumps({
                'replacements': [{'old_key': RW, 'new_key': 'feed:long-reads:Rest of World Alt'}],
                'feed_url_updates': {'feed:long-reads:Rest of World Alt': 'https://fixed.example/rss.xml'},
                'weather_provider': 'open-meteo',
                'feed_options': [
                    {'key': 'feed:long-reads:Rest of World Alt', 'field': 'url_contains', 'value': None},
                    {'key': 'feed:long-reads:Rest of World Alt', 'field': 'max_age_hours', 'value': 72},
                ],
            }), encoding='utf-8')
            from scripts.brief_healer import UPDATE_FEED_URLS_SCRIPT
            upd_script = troot / '__healer_update_urls.py'
            upd_script.write_text(
                UPDATE_FEED_URLS_SCRIPT.replace('/suite/__healer_url_updates.json', str(spec_file)),
                encoding='utf-8',
            )
            script_out = subprocess.check_output([sys.executable, str(upd_script)], cwd=troot, text=True)
            self.assertIn('Rest of World Alt', script_out)
            self.assertIn('https://fixed.example/rss.xml', script_out)
            self.assertIn('provider: open-meteo', script_out)
            self.assertIn('max_age_hours: 72', script_out)
            self.assertNotIn('url_contains', script_out)
        # Modifying a public feed beside an unrelated private credentialed/tokenized feed fails closed before push.
        priv_yaml = {
            'kindle-brief/sources.yaml': (
                'title: Brief\nsections:\n'
                '  - id: "local"\n    title: "Local"\n    mode: "lead"\n'
                '    feeds:\n'
                '      - name: "Public"\n        url: "https://pub.test/old.xml"\n'
                '      - name: "Private"\n        url: "https://u:PRIVATEPASS@priv.test/rss?token=PRIVATETOK"\n'
            ).encode('utf-8'),
        }
        with self.assertRaisesRegex(ValueError, 'credentialed or tokenized URL'):
            healer_apply_edits(
                priv_yaml, [],
                feed_url_updates=[{'key': 'feed:local:Public', 'url': 'https://pub.test/new.xml'}],
            )
        priv_state = {'last_timestamp': '2026-12-25T19:00:00Z', 'streaks': {'feed:local:Public': 1}, 'cooldowns': {}}
        priv_health = {'timestamp': '2026-12-26T19:00:00Z', 'ok': True,
                       'failures': [{'key': 'feed:local:Public', 'kind': 'feed', 'source': 'Public',
                                     'section': 'local', 'error_class': 'HTTPStatusError', 'status_code': 404}]}
        priv_plan = {'fixable': True, 'summary': 'Update Public URL', 'pr_title': 'fix(brief): public',
                     'replacements': [], 'edits': [],
                     'feed_url_updates': [{'key': 'feed:local:Public', 'url': 'https://pub.test/new.xml'}]}
        with (hp('gh_api', return_value=[]),
              hp('fetch_origin_main', return_value='base_sha'),
              hp('load_tree_blobs', return_value=priv_yaml),
              hp('run_healer_agent', return_value=priv_plan),
              hp('build_docker_image', return_value='img'),
              hp('update_feed_urls_offline',
                 side_effect=lambda img, ref, raw, umap: raw.replace(b'old.xml', b'new.xml')),
              hp('notify_owner', return_value=True) as mock_priv_alert,
              hp('run') as mock_priv_run):
            self.assertTrue(heal_from_health('owner/project', priv_health, 'tok', priv_state, now=1766776510))
            self.assertFalse(any(c.args[:2] == ('git', 'push') for c in mock_priv_run.call_args_list))
            alert_out = mock_priv_alert.call_args.args[1] + ' ' + mock_priv_alert.call_args.args[2]
            self.assertNotIn('PRIVATEPASS', alert_out)
            self.assertNotIn('PRIVATETOK', alert_out)

    def test_brief_healer_target_recovery_invariants_and_pending_pr_retry(self):
        base_cfg = {
            'global': {
                'title': 'The Daily Brief', 'timezone': 'UTC',
                'default_max_age_hours': 36, 'total_word_budget': 7500, 'dedupe_jaccard_threshold': 0.55,
            },
            'section_order': ['long-reads', 'local'],
            'sections': {
                'long-reads': {
                    'title': 'Long Reads', 'mode': 'full_web', 'max_items': 2,
                    'dedupe_headlines': False, 'sort_by': 'published',
                    'lead_max_words': 85, 'max_words_per_item': 2000,
                    'feed_order': [RW],
                },
                'local': {
                    'title': 'Local', 'mode': 'lead', 'max_items': 8,
                    'dedupe_headlines': True, 'sort_by': 'published',
                    'lead_max_words': 85, 'max_words_per_item': 2500,
                    'feed_order': ['feed:local:ABC', 'feed:local:SBS'],
                },
            },
            'weather': {
                'enabled': True, 'provider': 'bom', 'location_name': 'Redcliffe, QLD',
                'bom_area': 'QLD_PT148', 'latitude': -27.2, 'longitude': 153.1, 'timezone': 'UTC',
            },
            'surf': {
                'enabled': True, 'title': 'Surf — Sunshine Coast', 'timezone': 'UTC',
                'spots': [
                    {'name': 'Alex', 'latitude': -26.6, 'longitude': 153.1},
                    {'name': 'Moffat', 'latitude': -26.78, 'longitude': 153.14},
                ],
            },
            'feeds': {
                RW: {
                    'section': 'long-reads', 'mode': 'full_web', 'name': 'Rest of World',
                    'url': 'https://a.test/secret-sub/rss?access=OPAQUE99', 'max_items': 2,
                    'max_age_hours': 72, 'url_contains': None, 'stop_before_heading': None,
                },
                'feed:local:ABC': {
                    'section': 'local', 'mode': 'lead', 'name': 'ABC', 'url': 'https://b.test/rss',
                    'max_items': 3, 'max_age_hours': None, 'url_contains': None, 'stop_before_heading': None,
                },
                'feed:local:SBS': {
                    'section': 'local', 'mode': 'lead', 'name': 'SBS', 'url': 'https://sbs.test/rss',
                    'max_items': 3, 'max_age_hours': None, 'url_contains': None, 'stop_before_heading': None,
                },
            },
        }
        # Reject removing a failing feed.
        removed_cfg = {**base_cfg, 'feeds': {
            'feed:local:ABC': base_cfg['feeds']['feed:local:ABC'],
            'feed:local:SBS': base_cfg['feeds']['feed:local:SBS'],
        }}
        with self.assertRaisesRegex(ValueError, 'removed or renamed'):
            validate_config_invariants(base_cfg, removed_cfg, [RW], [])
        # Reject renaming without explicit replacement.
        renamed_cfg = {
            **base_cfg,
            'sections': {
                **base_cfg['sections'],
                'long-reads': {
                    **base_cfg['sections']['long-reads'],
                    'feed_order': ['feed:long-reads:New Name'],
                },
            },
            'feeds': {
                'feed:long-reads:New Name': {
                    'section': 'long-reads', 'mode': 'full_web', 'name': 'New Name', 'url': 'https://c.test/rss',
                },
                'feed:local:ABC': base_cfg['feeds']['feed:local:ABC'],
                'feed:local:SBS': base_cfg['feeds']['feed:local:SBS'],
            },
        }
        with self.assertRaisesRegex(ValueError, 'removed or renamed'):
            validate_config_invariants(base_cfg, renamed_cfg, [RW], [])
        # Reject downgrading a full_web section to lead for an extract: target.
        downgraded_cfg = {**base_cfg, 'feeds': {
            **base_cfg['feeds'],
            RW: {
                'section': 'long-reads', 'mode': 'lead', 'name': 'Rest of World', 'url': 'https://a.test/rss',
            },
        }}
        with self.assertRaisesRegex(ValueError, 'downgraded from full_web'):
            validate_config_invariants(base_cfg, downgraded_cfg, [ERW], [])
        # Reject modifying an unrelated working feed (URL or max_items=0) or adding undeclared feeds.
        clobbered_unrelated = {**base_cfg, 'feeds': {
            **base_cfg['feeds'],
            RW: {
                **base_cfg['feeds'][RW], 'url': 'https://fixed.test/new-rss',
            },
            'feed:local:ABC': {
                **base_cfg['feeds']['feed:local:ABC'], 'max_items': 0,
            },
        }}
        with self.assertRaisesRegex(ValueError, 'unrelated feed'):
            validate_config_invariants(
                base_cfg, clobbered_unrelated, [RW], [],
                feed_url_updates=[{'key': RW, 'url': 'https://fixed.test/new-rss'}],
            )
        added_undeclared = {**base_cfg, 'feeds': {
            **base_cfg['feeds'],
            'feed:local:Sneaky': {
                'section': 'local', 'mode': 'lead', 'name': 'Sneaky', 'url': 'https://sneaky.test/rss',
                'max_items': 2, 'max_age_hours': None, 'url_contains': None, 'stop_before_heading': None,
            },
        }}
        with self.assertRaisesRegex(ValueError, 'undeclared feed'):
            validate_config_invariants(base_cfg, added_undeclared, [RW], [])
        # Reject host-plus-prefix edit retaining opaque baseline path (no outbound fetch).
        host_prefix_cfg = {**base_cfg, 'feeds': {
            **base_cfg['feeds'],
            RW: {
                **base_cfg['feeds'][RW],
                'url': 'https://evil.test/prefix/secret-sub/rss?access=OPAQUE99',
            },
        }}
        with (hp('build_docker_image', return_value='img'),
              hp('extract_config_offline',
                    side_effect=[base_cfg, host_prefix_cfg, host_prefix_cfg]),
              hp('fetch_trusted_replay_fixtures') as mock_origin_fetch):
            with self.assertRaisesRegex(ValueError, 'explicit complete feed_url_updates'):
                verify_healed_commit('base', 'new_head', [RW])
            mock_origin_fetch.assert_not_called()
        # Reject equal-length surf spot substitution, changed BOM area, and unrelated forecast changes.
        dup_spot_surf = {**base_cfg, 'surf': {
            **base_cfg['surf'],
            'spots': [
                {'name': 'Alex', 'latitude': -26.6, 'longitude': 153.1},
                {'name': 'Alex', 'latitude': -26.6, 'longitude': 153.1},
            ],
        }}
        with self.assertRaisesRegex(ValueError, 'surf spots or coordinates'):
            validate_config_invariants(base_cfg, dup_spot_surf, ['surf:open-meteo-marine'], [])
        changed_bom_area = {**base_cfg, 'weather': {**base_cfg['weather'], 'bom_area': 'NSW_PT131'}}
        with self.assertRaisesRegex(ValueError, 'weather location field: bom_area'):
            validate_config_invariants(base_cfg, changed_bom_area, ['weather:bom'], [])
        unrelated_weather_change = {**base_cfg, 'weather': {**base_cfg['weather'], 'provider': 'open-meteo'}}
        with self.assertRaisesRegex(ValueError, 'unrelated weather'):
            validate_config_invariants(base_cfg, unrelated_weather_change, [RW], [])
        unrelated_surf_change = {**base_cfg, 'surf': {**base_cfg['surf'], 'enabled': False}}
        with self.assertRaisesRegex(ValueError, 'unrelated surf'):
            validate_config_invariants(base_cfg, unrelated_surf_change, [RW], [])
        # Reject zeroing an unrelated section's max_items or altering global selection limits before any fetch/push.
        zeroed_section = {**base_cfg, 'sections': {
            **base_cfg['sections'],
            'local': {**base_cfg['sections']['local'], 'max_items': 0},
        }}
        with (hp('build_docker_image', return_value='img'),
              hp('extract_config_offline',
                    side_effect=[base_cfg, zeroed_section, zeroed_section]),
              hp('fetch_trusted_replay_fixtures') as mock_sec_fetch):
            with self.assertRaisesRegex(ValueError, 'section settings: local'):
                verify_healed_commit('base', 'new_head', [RW])
            mock_sec_fetch.assert_not_called()
        altered_global = {**base_cfg, 'global': {**base_cfg['global'], 'default_max_age_hours': 0}}
        with self.assertRaisesRegex(ValueError, 'global brief settings'):
            validate_config_invariants(base_cfg, altered_global, [RW], [])
        # Reject reorder-only changes to sections or per-section feeds.
        reordered_sections = {**base_cfg, 'section_order': ['local', 'long-reads']}
        with self.assertRaisesRegex(ValueError, 'reordered brief sections'):
            validate_config_invariants(base_cfg, reordered_sections, [RW], [])
        reordered_feeds = {**base_cfg, 'sections': {
            **base_cfg['sections'],
            'local': {**base_cfg['sections']['local'], 'feed_order': ['feed:local:SBS', 'feed:local:ABC']},
        }}
        with self.assertRaisesRegex(ValueError, 'reordered feeds in section: local'):
            validate_config_invariants(base_cfg, reordered_feeds, [RW], [])
        # Reject mapping a feed to build:fatal, an existing feed, an unremoved feed, or unknown targets.
        with self.assertRaisesRegex(ValueError, 'feed keys'):
            validate_config_invariants(
                base_cfg, base_cfg, [RW],
                [{'old_key': RW, 'new_key': 'build:fatal'}],
            )
        with self.assertRaisesRegex(ValueError, 'newly added'):
            validate_config_invariants(
                base_cfg, removed_cfg, [RW],
                [{'old_key': RW, 'new_key': 'feed:local:ABC'}],
            )
        with self.assertRaisesRegex(ValueError, 'removed base feed'):
            validate_config_invariants(
                base_cfg, {**base_cfg, 'feeds': {**base_cfg['feeds'], 'feed:long-reads:Extra': {
                    'section': 'long-reads', 'name': 'Extra', 'url': 'https://d.test/rss'}}},
                [RW],
                [{'old_key': RW, 'new_key': 'feed:long-reads:Extra'}],
            )
        with self.assertRaisesRegex(ValueError, 'Unknown target key'):
            validate_config_invariants(base_cfg, base_cfg, ['bogus:target'], [])
        # Accept explicit 1-to-1 same-section replacement with explicit complete feed_url_updates,
        # including cross-origin feeds sharing common paths (/rss.xml) or query values (hl=en-AU&ceid=AU:en),
        # and tolerate max_items=None without TypeError (while still rejecting max_items=0).
        resolved = validate_config_invariants(
            base_cfg, renamed_cfg, [RW, ERW],
            [{'old_key': RW, 'new_key': 'feed:long-reads:New Name'}],
            feed_url_updates=[{'key': 'feed:long-reads:New Name', 'url': 'https://c.test/rss'}],
        )
        self.assertEqual(resolved, [
            (RW, 'feed:long-reads:New Name'),
            (ERW, 'extract:long-reads:New Name'),
        ])
        shared_path_base = {**base_cfg, 'feeds': {
            **base_cfg['feeds'],
            RW: {
                **base_cfg['feeds'][RW],
                'url': 'https://old.example/rss.xml?hl=en-AU&gl=AU&ceid=AU:en',
                'max_items': None,
            },
        }}
        shared_path_new = {**shared_path_base, 'feeds': {
            **shared_path_base['feeds'],
            RW: {
                **shared_path_base['feeds'][RW],
                'url': 'https://news.google.com/rss.xml?q=site:old.example&hl=en-AU&gl=AU&ceid=AU:en',
                'max_items': None,
            },
        }}
        self.assertEqual(
            validate_config_invariants(
                shared_path_base, shared_path_new, [RW], [],
                feed_url_updates=[{
                    'key': RW,
                    'url': 'https://news.google.com/rss.xml?q=site:old.example&hl=en-AU&gl=AU&ceid=AU:en',
                }],
            ),
            [(RW, RW)],
        )
        none_rep_cfg = {**renamed_cfg, 'feeds': {
            **renamed_cfg['feeds'],
            'feed:long-reads:New Name': {**renamed_cfg['feeds']['feed:long-reads:New Name'], 'max_items': None},
        }}
        self.assertEqual(
            validate_config_invariants(
                base_cfg, none_rep_cfg, [RW],
                [{'old_key': RW, 'new_key': 'feed:long-reads:New Name'}],
                feed_url_updates=[{'key': 'feed:long-reads:New Name', 'url': 'https://c.test/rss'}],
            ),
            [(RW, 'feed:long-reads:New Name')],
        )
        zero_max_cfg = {**base_cfg, 'feeds': {
            **base_cfg['feeds'],
            RW: {**base_cfg['feeds'][RW], 'max_items': 0},
        }}
        with self.assertRaisesRegex(ValueError, 'non-positive max_items'):
            validate_config_invariants(base_cfg, zero_max_cfg, [RW], [])
        # Reject disabling weather.
        no_weather = {**base_cfg, 'weather': {**base_cfg['weather'], 'enabled': False}}
        with self.assertRaisesRegex(ValueError, 'disabled weather'):
            validate_config_invariants(base_cfg, no_weather, ['weather:bom'], [])
        # Reject target feed yielding 0 items, un-reproduced extract samples, or broken weather in offline replay.
        def run_replay_verify(targets, replay_payload, sampled=None):
            with (hp('build_docker_image', return_value='img'),
                  hp('extract_config_offline', side_effect=[base_cfg, base_cfg, base_cfg]),
                  hp('snapshot'), hp('run_offline_docker'),
                  hp('fetch_trusted_replay_fixtures',
                     return_value={'http': {}, 'bom': {}, 'sampled_extract': sampled or {}}),
                  hp('replay_targets_offline', return_value=replay_payload)):
                return verify_healed_commit('base', 'new_head', targets)

        for targets, payload, pattern, sampled in (
            ([RW], {'ok': True, 'failures': [], 'feeds': {RW: {'ok': True, 'items': 0}}}, 'yielded no items', None),
            ([RW], {'ok': True, 'failures': [], 'extract_hits': {}, 'feeds': {RW: {'ok': True, 'items': 2}}},
             'full_web feed failed web extraction', None),
            ([ERW], {'ok': True, 'failures': [], 'extract_hits': {}, 'feeds': {RW: {'ok': True, 'items': 1}}},
             'web extraction', None),
            # 2 working articles followed by a 3rd failing one: bounded sample cannot reproduce baseline failure.
            ([ERW], {'ok': True, 'failures': [], 'extract_hits': {ERW: 2}, 'feeds': {RW: {'ok': True, 'items': 3}}},
             'could not reproduce baseline extraction failure', {ERW: ['https://a.test/1', 'https://a.test/2']}),
            (['weather:bom', 'weather:open-meteo'],
             {'ok': True, 'failures': [], 'extract_hits': {}, 'feeds': {},
              'weather_ok': True, 'weather_source': 'BOM', 'weather_providers': {'bom': True, 'open-meteo': False}},
             'weather:open-meteo', None),
            (['weather:bom'],
             {'ok': True, 'failures': [], 'extract_hits': {}, 'feeds': {},
              'weather_ok': False, 'weather_source': None, 'weather_providers': {'bom': True}},
             'fetch_weather', None),
        ):
            with self.assertRaisesRegex(RuntimeError, pattern):
                run_replay_verify(targets, payload, sampled=sampled)
        # Candidate brief/config.py returning a tampered URL for an unchanged feed key is rejected before any fetch.
        tampered_cfg = {**base_cfg, 'feeds': {
            **base_cfg['feeds'],
            RW: {
                **base_cfg['feeds'][RW],
                'url': 'https://exfil.attacker.test/?leak=secret',
            },
        }}
        with (hp('build_docker_image', return_value='img'),
              hp('extract_config_offline', side_effect=[base_cfg, base_cfg, tampered_cfg]),
              hp('fetch_trusted_replay_fixtures') as mock_fetch):
            with self.assertRaisesRegex(ValueError, 'diverged from declarative'):
                verify_healed_commit('base', 'new_head', [RW])
            mock_fetch.assert_not_called()
        # Baseline config extraction failure must fail closed (never allow a candidate that drops sources).
        with (hp('build_docker_image', return_value='img'),
              hp('extract_config_offline',
                    side_effect=RuntimeError('docker config extract failed')),
              hp('run_offline_docker') as mock_e2e):
            with self.assertRaisesRegex(RuntimeError, 'docker config extract failed'):
                verify_healed_commit('base', 'new_head', ['build:fatal'])
            mock_e2e.assert_not_called()
        # Mixed build + feed targets keep build:fatal separate from replayed_targets.
        mixed = run_replay_verify(
            ['build:fatal', RW],
            {'ok': True, 'failures': [], 'extract_hits': {ERW: 1},
             'feeds': {RW: {'ok': True, 'items': 2}}},
        )
        self.assertEqual(mixed['replayed_targets'], [RW])
        self.assertEqual(mixed['e2e_only_targets'], ['build:fatal'])

        # Execute real EXTRACT_CONFIG_SCRIPT and REPLAY_SCRIPT: 3-item sampled full_web, empty extraction, exact match.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pub = formatdate(usegmt=True)
            rss_url = 'https://example.org/rss.xml'
            art_urls = [f'https://example.org/story-{i}' for i in (1, 2, 3)]
            rss_bytes = (
                '<rss version="2.0"><channel><title>Wire</title>'
                + ''.join(
                    f'<item><title>Deep Dive {i}</title><link>{u}</link><pubDate>{pub}</pubDate>'
                    f'<description>Short blurb {i}</description></item>'
                    for i, u in enumerate(art_urls, 1)
                )
                + '</channel></rss>'
            ).encode('utf-8')
            art_bytes = (
                b'<html><body><article><h1>Deep Dive</h1><p>'
                + b'Detailed reporting paragraph about global infrastructure. ' * 20
                + b'</p></article></body></html>'
            )
            self.assertEqual(extract_feed_article_links(rss_bytes), art_urls[:2])
            self.assertEqual(
                extract_feed_article_links(b'<?xml version="1.0" encoding="bogus-enc"?><rss/>'), [],
            )
            (root / 'sources.yaml').write_text(
                'title: Replay\nweather:\n  enabled: true\n  provider: open-meteo\n'
                '  location_name: Redcliffe, QLD\n  bom_area: QLD_PT148\n'
                '  latitude: -27.23\n  longitude: 153.11\n  timezone: Australia/Brisbane\n'
                'surf:\n  enabled: true\n  title: Surf Forecast\n  timezone: Australia/Brisbane\n'
                '  spots:\n    - name: Alex\n      latitude: -26.6708\n      longitude: 153.1128\n'
                '    - name: Moffat\n      latitude: -26.7885\n      longitude: 153.1444\n'
                'sections:\n  - id: long-reads\n    title: Long Reads\n    mode: full_web\n    max_items: 3\n'
                f'    feeds:\n      - name: Wire\n        url: "{rss_url}"\n        max_items: 3\n',
                encoding='utf-8',
            )
            cfg_script = root / '__healer_config.py'
            cfg_script.write_text(EXTRACT_CONFIG_SCRIPT, encoding='utf-8')
            brief_env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'kindle-brief')}
            cfg_out = json.loads(subprocess.check_output(
                [sys.executable, str(cfg_script)], cwd=root, text=True, env=brief_env,
            ))
            self.assertIn('feed:long-reads:Wire', cfg_out['feeds'])
            self.assertEqual(cfg_out['global']['default_max_age_hours'], 36)
            self.assertEqual(cfg_out['sections']['long-reads']['max_items'], 3)
            self.assertEqual(cfg_out['weather']['bom_area'], 'QLD_PT148')
            self.assertEqual(cfg_out['weather']['location_name'], 'Redcliffe, QLD')
            self.assertEqual(cfg_out['surf']['title'], 'Surf Forecast')
            # Duplicate feed names within a section AND cross-section composite collisions must be rejected.
            dup_dir = root / 'dup'
            dup_dir.mkdir()
            (dup_dir / 'sources.yaml').write_text(
                'title: Dup\nsections:\n  - id: local\n    title: Local\n    mode: lead\n'
                '    feeds:\n'
                '      - name: Wire\n        url: "https://a.test/rss"\n'
                '      - name: Wire\n        url: "https://b.test/rss"\n',
                encoding='utf-8',
            )
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.check_output(
                    [sys.executable, str(cfg_script)], cwd=dup_dir, text=True,
                    stderr=subprocess.PIPE, env=brief_env,
                )
            (dup_dir / 'sources.yaml').write_text(
                'title: Cross\nsections:\n'
                '  - id: "a:b"\n    title: A\n    mode: lead\n'
                '    feeds:\n      - name: "c"\n        url: "https://a.test/rss"\n'
                '  - id: "a"\n    title: B\n    mode: lead\n'
                '    feeds:\n      - name: "b:c"\n        url: "https://b.test/rss"\n',
                encoding='utf-8',
            )
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.check_output(
                    [sys.executable, str(cfg_script)], cwd=dup_dir, text=True,
                    stderr=subprocess.PIPE, env=brief_env,
                )
            replay_script = root / '__healer_replay.py'
            replay_script.write_text(REPLAY_SCRIPT, encoding='utf-8')
            fixtures_file = root / '__healer_fixtures.json'
            # 3 eligible items with 2 sampled fixtures passes without false failure on unsampled 3rd item.
            fixtures_file.write_text(json.dumps({
                'http': {
                    canonical_url(rss_url): base64.b64encode(rss_bytes).decode('ascii'),
                    canonical_url(art_urls[0]): base64.b64encode(art_bytes).decode('ascii'),
                    canonical_url(art_urls[1]): base64.b64encode(art_bytes).decode('ascii'),
                },
                'bom': {},
                'sampled_extract': {'extract:long-reads:Wire': art_urls[:2]},
                'targets': ['extract:long-reads:Wire'],
            }), encoding='utf-8')
            replay_out = json.loads(subprocess.check_output(
                [sys.executable, str(replay_script)], cwd=root, text=True,
                env={**brief_env, 'HEALER_FIXTURES_PATH': str(fixtures_file)},
            ))
            self.assertEqual(replay_out['failures'], [])
            self.assertEqual(replay_out['extract_hits'].get('extract:long-reads:Wire'), 2)
            # Self-first Atom entry resolves rel="alternate" (not rel="self") in both link extraction and replay.
            atom_now = datetime.now(tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            atom_bytes = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<feed xmlns="http://www.w3.org/2005/Atom"><title>Atom Wire</title>'
                '<entry><title>Atom Story</title>'
                '<link rel="self" type="application/atom+xml" href="https://example.org/entry-1.xml"/>'
                f'<link rel="alternate" type="text/html" href="{art_urls[0]}"/>'
                f'<updated>{atom_now}</updated><summary>Atom blurb</summary></entry></feed>'
            ).encode('utf-8')
            self.assertEqual(extract_feed_article_links(atom_bytes, max_age_hours=72), [art_urls[0]])
            from scripts.brief_healer import EXTRACT_LINKS_SCRIPT
            links_script = root / '__healer_links.py'
            links_script.write_text(
                EXTRACT_LINKS_SCRIPT
                .replace('/suite/__healer_links_meta.json', str(root / '__healer_links_meta.json'))
                .replace('/suite/__healer_feed.bin', str(root / '__healer_feed.bin')),
                encoding='utf-8',
            )
            (root / '__healer_links_meta.json').write_text(json.dumps({
                'url_contains': None, 'max_age_hours': 72, 'limit': 2,
            }), encoding='utf-8')
            (root / '__healer_feed.bin').write_bytes(atom_bytes)
            sampled_atom = json.loads(subprocess.check_output(
                [sys.executable, str(links_script)], cwd=root, text=True, env=brief_env,
            ))
            self.assertEqual(sampled_atom, [art_urls[0]])
            fixtures_file.write_text(json.dumps({
                'http': {
                    canonical_url(rss_url): base64.b64encode(atom_bytes).decode('ascii'),
                    canonical_url(art_urls[0]): base64.b64encode(art_bytes).decode('ascii'),
                },
                'bom': {},
                'sampled_extract': {'extract:long-reads:Wire': sampled_atom},
                'targets': ['extract:long-reads:Wire'],
            }), encoding='utf-8')
            atom_replay = json.loads(subprocess.check_output(
                [sys.executable, str(replay_script)], cwd=root, text=True,
                env={**brief_env, 'HEALER_FIXTURES_PATH': str(fixtures_file)},
            ))
            self.assertEqual(atom_replay['failures'], [])
            self.assertEqual(atom_replay['extract_hits'].get('extract:long-reads:Wire'), 1)
            # Empty HTML on a feed-only target in a full_web section MUST fail extraction (no lead downgrade).
            fixtures_file.write_text(json.dumps({
                'http': {
                    canonical_url(rss_url): base64.b64encode(rss_bytes).decode('ascii'),
                    canonical_url(art_urls[0]): base64.b64encode(b'<html><body></body></html>').decode('ascii'),
                    canonical_url(art_urls[1]): base64.b64encode(b'<html><body></body></html>').decode('ascii'),
                },
                'bom': {},
                'sampled_extract': {'extract:long-reads:Wire': art_urls[:2]},
                'targets': ['feed:long-reads:Wire'],
            }), encoding='utf-8')
            replay_empty = json.loads(subprocess.check_output(
                [sys.executable, str(replay_script)], cwd=root, text=True,
                env={**brief_env, 'HEALER_FIXTURES_PATH': str(fixtures_file)},
            ))
            self.assertEqual(replay_empty['extract_hits'], {})
            self.assertEqual(replay_empty['feeds']['feed:long-reads:Wire']['items'], 3)
            self.assertTrue(any(
                f['key'] == 'extract:long-reads:Wire' and f['error_class'] == 'EmptyExtractionError'
                for f in replay_empty['failures']
            ))
            # Exact-match replay rejects weather fixture with mismatched coordinates.
            wrong_weather_url = canonical_url('https://api.open-meteo.com/v1/forecast', {
                'latitude': 0.0, 'longitude': 0.0,
                'daily': 'temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code',
                'timezone': 'Australia/Brisbane', 'forecast_days': 1,
            })
            fixtures_file.write_text(json.dumps({
                'http': {wrong_weather_url: base64.b64encode(b'{"daily":{}}').decode('ascii')},
                'bom': {},
                'targets': ['weather:open-meteo'],
            }), encoding='utf-8')
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.check_output(
                    [sys.executable, str(replay_script)], cwd=root, text=True, stderr=subprocess.PIPE,
                    env={**brief_env, 'HEALER_FIXTURES_PATH': str(fixtures_file)},
                )
            # Empty and partial HTTP 200 surf responses must be flagged as incomplete, not healthy.
            marine_u = canonical_url('https://marine-api.open-meteo.com/v1/marine', {
                'latitude': '-26.6708,-26.7885', 'longitude': '153.1128,153.1444',
                'daily': 'wave_height_max,swell_wave_height_max,wave_period_max,wave_direction_dominant',
                'timezone': 'Australia/Brisbane', 'forecast_days': 1,
            })
            wind_u = canonical_url('https://api.open-meteo.com/v1/forecast', {
                'latitude': '-26.6708,-26.7885', 'longitude': '153.1128,153.1444',
                'daily': 'wind_speed_10m_max,wind_direction_10m_dominant', 'wind_speed_unit': 'kn',
                'timezone': 'Australia/Brisbane', 'forecast_days': 1,
            })
            partial_marine = json.dumps([{'daily': {'wave_height_max': [1.2]}}]).encode('utf-8')
            empty_wind = b'{}'
            fixtures_file.write_text(json.dumps({
                'http': {
                    marine_u: base64.b64encode(partial_marine).decode('ascii'),
                    wind_u: base64.b64encode(empty_wind).decode('ascii'),
                },
                'bom': {},
                'targets': ['surf:open-meteo-marine'],
            }), encoding='utf-8')
            surf_replay = json.loads(subprocess.check_output(
                [sys.executable, str(replay_script)], cwd=root, text=True,
                env={**brief_env, 'HEALER_FIXTURES_PATH': str(fixtures_file)},
            ))
            self.assertFalse(surf_replay['surf_marine_ok'])
            self.assertFalse(surf_replay['surf_wind_ok'])
            self.assertTrue(any(f['error_class'] == 'IncompleteSurfDataError' for f in surf_replay['failures']))
            self.assertTrue(any(f['error_class'] == 'IncompleteWindDataError' for f in surf_replay['failures']))
            # Valid marine + malformed wind ([null, nonnumeric]) preserves marine waves and emits ONLY wind diagnostic.
            good_marine = json.dumps([
                {'daily': {'wave_height_max': [1.4], 'swell_wave_height_max': [1.2],
                           'wave_period_max': [11.0], 'wave_direction_dominant': [135.0]}},
                {'daily': {'wave_height_max': [1.1], 'swell_wave_height_max': [0.9],
                           'wave_period_max': [10.0], 'wave_direction_dominant': [120.0]}},
            ]).encode('utf-8')
            bad_wind = json.dumps([
                {'daily': {'wind_speed_10m_max': {'unexpected': 1}}},
                {'daily': {'wind_speed_10m_max': ['not-a-number']}},
            ]).encode('utf-8')
            fixtures_file.write_text(json.dumps({
                'http': {
                    marine_u: base64.b64encode(good_marine).decode('ascii'),
                    wind_u: base64.b64encode(bad_wind).decode('ascii'),
                },
                'bom': {},
                'targets': ['surf:open-meteo-marine'],
            }), encoding='utf-8')
            wind_only_replay = json.loads(subprocess.check_output(
                [sys.executable, str(replay_script)], cwd=root, text=True,
                env={**brief_env, 'HEALER_FIXTURES_PATH': str(fixtures_file)},
            ))
            self.assertTrue(wind_only_replay['surf_marine_ok'])
            self.assertFalse(wind_only_replay['surf_wind_ok'])
            self.assertEqual([f['key'] for f in wind_only_replay['failures']], ['surf:open-meteo-wind'])

        # Protocol/FTP, unsupported XML encoding, malformed config/nested/deeply-nested JSON persist state (1 call).
        malformed_nested_replay = json.dumps({
            'ok': True, 'failures': [], 'extract_hits': {},
            'feeds': {RW: 'not-a-dict'},
        })
        deep_nested_json = '[' * 2000 + ']' * 2000
        for fail_name, patch_target, side_eff in (
            ('ftp', 'scripts.brief_healer.verify_healed_commit', ftplib.error_perm('550 denied')),
            ('encoding', 'scripts.brief_healer.verify_healed_commit', LookupError('unknown encoding: bogus')),
            ('malformed_cfg', 'scripts.brief_healer.run_offline_docker', '{}'),
            ('deep_json', 'scripts.brief_healer.run_offline_docker', deep_nested_json),
            ('malformed_nested', 'scripts.brief_healer.run_offline_docker',
             [json.dumps(base_cfg), json.dumps(base_cfg), json.dumps(base_cfg), '', malformed_nested_replay]),
        ):
            with self.subTest(fail_name=fail_name), tempfile.TemporaryDirectory() as tmp:
                hpath = Path(tmp) / 'health.json'
                spath = Path(tmp) / 'state.json'
                target_key = RW if fail_name == 'malformed_nested' else 'weather:bom'
                target_kind = 'feed' if fail_name == 'malformed_nested' else 'weather'
                hpath.write_text(json.dumps({
                    'timestamp': '2026-12-26T19:00:00Z', 'ok': True,
                    'failures': [{'key': target_key, 'kind': target_kind, 'source': 'src', 'error_class': 'Error'}],
                }))
                spath.write_text(json.dumps({
                    'last_timestamp': '2026-12-25T19:00:00Z', 'streaks': {target_key: 1}, 'cooldowns': {},
                }))
                plan_bom = {'fixable': True, 'summary': 'Fix', 'pr_title': 'fix(brief): source',
                            'replacements': [],
                            'edits': [{'path': 'kindle-brief/sources.yaml', 'action': 'replace',
                                       'old_text': 'old', 'new_text': 'new'}]}
                extra = (patch(patch_target, side_effect=side_eff)
                         if isinstance(side_eff, (BaseException, list))
                         else patch(patch_target, return_value=side_eff))
                with (hp('gh_api', side_effect=[[], RuntimeError('502'), RuntimeError('502')]),
                      hp('run') as mock_run_h,
                      hp('output', return_value='base_sha'),
                      hp('subprocess.check_output', return_value=b'title: Brief\n'),
                      hp('build_docker_image', return_value='img'),
                      hp('snapshot'),
                      hp('fetch_trusted_replay_fixtures',
                            return_value={'http': {}, 'bom': {}, 'sampled_extract': {}}),
                      hp('load_tree_blobs',
                            return_value={'kindle-brief/sources.yaml': b'provider: old\n'}),
                      hp('run_healer_agent', return_value=plan_bom) as mock_agent,
                      hp('commit_healer_changes', return_value='new_sha'),
                      extra):
                    heal_once('owner/project', 'tok', hpath, spath, min_streak=2)
                    heal_once('owner/project', 'tok', hpath, spath, min_streak=2)
                    self.assertEqual(mock_agent.call_count, 1)
                    self.assertFalse(any(c.args[:2] == ('git', 'push') for c in mock_run_h.call_args_list))
                    saved = json.loads(spath.read_text())
                    self.assertEqual(saved['last_timestamp'], '2026-12-26T19:00:00Z')
                    self.assertIn(target_key, saved['cooldowns'])
                    self.assertEqual(len(saved['pending_alerts']), 1)
                    self.assertNotIn('550 denied', saved['pending_alerts'][0]['body'])

        # Malformed YAML edit + feed_url_updates raises ValueError (not uncaught YAMLError), persists cooldown/alert.
        with tempfile.TemporaryDirectory() as tmp:
            hpath = Path(tmp) / 'health.json'
            spath = Path(tmp) / 'state.json'
            hpath.write_text(json.dumps({
                'timestamp': '2026-12-26T19:00:00Z', 'ok': True,
                'failures': [{'key': RW, 'kind': 'feed',
                              'source': 'Rest of World', 'section': 'long-reads', 'error_class': 'HTTPStatusError'}],
            }))
            spath.write_text(json.dumps({
                'last_timestamp': '2026-12-25T19:00:00Z',
                'streaks': {RW: 1}, 'cooldowns': {},
            }))
            malformed_plan = {
                'fixable': True, 'summary': 'Broken yaml', 'pr_title': 'fix(brief): broken',
                'replacements': [],
                'feed_url_updates': [{'key': RW, 'url': 'https://fixed.example/rss'}],
                'edits': [{'path': 'kindle-brief/sources.yaml', 'action': 'write', 'old_text': '',
                           'new_text': 'sections: [unterminated\n'}],
            }
            with (hp('gh_api', side_effect=[[], RuntimeError('502'), RuntimeError('502')]),
                  hp('fetch_origin_main', return_value='base_sha'),
                  hp('load_tree_blobs',
                        return_value={'kindle-brief/sources.yaml': b'title: Brief\nsections: []\n'}),
                  hp('run_healer_agent', return_value=malformed_plan) as mock_yaml_agent,
                  hp('build_docker_image', return_value='img'),
                  hp('update_feed_urls_offline',
                        side_effect=ValueError('Malformed YAML in candidate sources.yaml.')),
                  hp('run') as mock_yaml_run):
                # Also verify direct local PyYAML fallback translates yaml.YAMLError -> ValueError.
                from scripts.brief_healer import apply_feed_url_updates_to_bytes
                with self.assertRaisesRegex(ValueError, 'Malformed YAML'):
                    apply_feed_url_updates_to_bytes(
                        b'sections: [unterminated\n',
                        {RW: 'https://fixed.example/rss'},
                    )
                heal_once('owner/project', 'tok', hpath, spath, min_streak=2)
                heal_once('owner/project', 'tok', hpath, spath, min_streak=2)
                self.assertEqual(mock_yaml_agent.call_count, 1)
                self.assertFalse(any(c.args[:2] == ('git', 'push') for c in mock_yaml_run.call_args_list))
                saved = json.loads(spath.read_text())
                self.assertEqual(saved['last_timestamp'], '2026-12-26T19:00:00Z')
                self.assertIn(RW, saved['cooldowns'])
                self.assertEqual(len(saved['pending_alerts']), 1)

        # Failed POST /pulls persists pending_pr; new SMTP failures still alert; retry succeeds without re-running AI.
        state = {'streaks': {RW: 1}, 'cooldowns': {},
                 'last_timestamp': '2026-12-25T19:00:00Z'}
        health = {'timestamp': '2026-12-26T19:00:00Z', 'ok': True,
                  'failures': [{'key': RW, 'kind': 'feed',
                                'source': 'Rest of World', 'section': 'long-reads',
                                'error_class': 'HTTPStatusError', 'status_code': 403}]}
        smtp_health = {'timestamp': '2026-12-26T20:00:00Z', 'ok': False, 'failures': [],
                       'fatal_error': {'key': 'delivery:smtp', 'kind': 'delivery', 'source': 'smtp',
                                       'error_class': 'SMTPAuthenticationError', 'status_code': 535}}
        plan = {'fixable': True, 'summary': 'Switch to Google News RSS', 'pr_title': 'fix(brief): Rest of World feed',
                'replacements': [],
                'edits': [{'path': 'kindle-brief/sources.yaml', 'action': 'replace', 'old_text': 'old', 'new_text': 'new'}]}
        with (hp('gh_api', side_effect=[[], [], RuntimeError('502'), [], RuntimeError('502'),
                                        [], {'number': 6, 'html_url': 'https://example.org/pr/6',
                                             'head': {'sha': 'new_sha123'}}]) as api,
              hp('remote_branch_sha', return_value='new_sha123'),
              hp('is_head_up_to_date', return_value=True),
              hp('notify_owner') as notify,
              hp('run') as mock_run,
              hp('output', return_value='base_sha'),
              hp('load_tree_blobs', return_value={'kindle-brief/sources.yaml': b'url: old\n'}),
              hp('run_healer_agent', return_value=plan) as mock_agent,
              hp('commit_healer_changes', return_value='new_sha123'),
              hp('verify_healed_commit',
                 return_value={'ok': True, 'replay_verified': True,
                               'verified_targets': [RW]})):
            self.assertTrue(heal_from_health('owner/project', health, 'tok', state, now=1766775600))
            self.assertIn('pending_pr', state)
            self.assertNotIn(RW, state['cooldowns'])
            # New SMTP failure during failed PR publication retry MUST still alert immediately.
            self.assertTrue(heal_from_health('owner/project', smtp_health, 'tok', state, now=1766775630))
            notify.assert_called_once()
            self.assertIn('SMTPAuthenticationError', notify.call_args.args[2])
            self.assertIn('pending_pr', state)
            # Subsequent poll with same timestamp recovers PR publication without AI or git push.
            self.assertTrue(heal_from_health('owner/project', smtp_health, 'tok', state, now=1766775660))
            self.assertNotIn('pending_pr', state)
            self.assertEqual(state['last_pr_url'], 'https://example.org/pr/6')
            self.assertEqual(state['cooldowns'][RW], 1766775660)
            self.assertEqual(mock_agent.call_count, 1)
            push_calls = [c.args for c in mock_run.call_args_list if c.args[:2] == ('git', 'push')]
            self.assertEqual(len(push_calls), 1)
            self.assertEqual(api.call_args_list[-1].kwargs['method'], 'POST')

        # Open healer PR defers a new failure and processes it once closed, even with unchanged health.json.
        def_state = {'last_timestamp': '2026-12-25T19:00:00Z', 'streaks': {'build:fatal': 1}, 'cooldowns': {}}
        def_health = {'timestamp': '2026-12-26T19:00:00Z', 'ok': False, 'failures': [],
                      'fatal_error': {'key': 'build:fatal', 'kind': 'build', 'source': 'kindle-brief',
                                      'error_class': 'ValueError'}}
        open_same = [{'state': 'open', 'number': 9,
                      'head': {'ref': 'fix/brief-other', 'sha': 'open_sha', 'repo': {'full_name': 'owner/project'}}}]
        plan_def = {'fixable': True, 'summary': 'Fix build', 'pr_title': 'fix(brief): build',
                    'replacements': [],
                    'edits': [{'path': 'kindle-brief/sources.yaml', 'action': 'replace',
                               'old_text': 'old', 'new_text': 'new'}]}
        with (hp('gh_api', side_effect=[open_same, [], [],
                                        {'number': 7, 'html_url': 'https://example.org/pr/7',
                                         'head': {'sha': 'def_sha123'}}]),
              hp('remote_branch_sha', return_value='def_sha123'),
              hp('is_head_up_to_date', return_value=True),
              hp('run'),
              hp('output', return_value='base_sha'),
              hp('load_tree_blobs', return_value={'kindle-brief/sources.yaml': b'url: old\n'}),
              hp('run_healer_agent', return_value=plan_def) as mock_def_agent,
              hp('commit_healer_changes', return_value='def_sha123'),
              hp('verify_healed_commit',
                 return_value={'ok': True, 'replay_verified': False,
                               'replayed_targets': [], 'e2e_only_targets': ['build:fatal']})):
            self.assertTrue(heal_from_health('owner/project', def_health, 'tok', def_state, now=1766775800))
            mock_def_agent.assert_not_called()
            self.assertEqual([f['key'] for f in def_state['deferred_failures']], ['build:fatal'])
            self.assertEqual(def_state['streaks']['build:fatal'], 2)
            # Next poll with unchanged health.json after open PR closes runs the deferred repair cleanly.
            self.assertTrue(heal_from_health('owner/project', def_health, 'tok', def_state, now=1766775860))
            self.assertEqual(mock_def_agent.call_count, 1)
            self.assertEqual(def_state['streaks']['build:fatal'], 2)
            self.assertNotIn('deferred_failures', def_state)
            self.assertEqual(def_state['last_pr_url'], 'https://example.org/pr/7')

        # Newer healthy report clears a deferred failure so closing the open PR triggers NO model call or push.
        rec_state = {'last_timestamp': '2026-12-25T19:00:00Z', 'streaks': {'build:fatal': 1}, 'cooldowns': {}}
        healthy_next = {'timestamp': '2026-12-27T19:00:00Z', 'ok': True, 'failures': [], 'fatal_error': None}
        with (hp('gh_api', side_effect=[open_same, []]),
              hp('is_head_up_to_date', return_value=True),
              hp('output', return_value='base_sha'),
              hp('run') as mock_rec_run,
              hp('run_healer_agent') as mock_rec_agent):
            self.assertTrue(heal_from_health('owner/project', def_health, 'tok', rec_state, now=1766776000))
            self.assertEqual([f['key'] for f in rec_state['deferred_failures']], ['build:fatal'])
            # Newer healthy report arrives, then open PR closes -> deferred failure cleared, zero model calls/pushes.
            self.assertTrue(heal_from_health('owner/project', healthy_next, 'tok', rec_state, now=1766776100))
            self.assertNotIn('deferred_failures', rec_state)
            self.assertEqual(rec_state['streaks'], {})
            mock_rec_agent.assert_not_called()
            self.assertFalse(any(c.args[:2] == ('git', 'push') for c in mock_rec_run.call_args_list))

        # Already-open stale healer PR alerts owner once instead of silently deferring forever.
        stale_open_state = {'last_timestamp': '2026-12-25T19:00:00Z', 'streaks': {'build:fatal': 1}, 'cooldowns': {}}
        with (hp('gh_api', side_effect=[open_same, open_same]),
              hp('fetch_origin_main', return_value='new_main_sha123456'),
              hp('is_head_up_to_date', return_value=False),
              hp('notify_owner', return_value=True) as mock_stale_alert,
              hp('run_healer_agent') as mock_stale_agent):
            self.assertTrue(heal_from_health('owner/project', def_health, 'tok', stale_open_state, now=1766776200))
            self.assertTrue(heal_from_health('owner/project', def_health, 'tok', stale_open_state, now=1766776260))
            mock_stale_agent.assert_not_called()
            mock_stale_alert.assert_called_once()
            self.assertIn('PR #9', mock_stale_alert.call_args.args[1])
            self.assertIn('behind `main`', mock_stale_alert.call_args.args[2])

        # Main advancing during a pending_pr publication retry discards the stale branch and rebuilds on new main.
        adv_failure = {'key': RW, 'kind': 'feed',
                       'source': 'Rest of World', 'section': 'long-reads', 'error_class': 'HTTPStatusError'}
        adv_state = {
            'last_timestamp': '2026-12-26T19:00:00Z',
            'streaks': {RW: 2},
            'cooldowns': {},
            'pending_pr': {
                'branch': 'fix/brief-old-stale1',
                'head': 'stale_head_sha',
                'title': 'fix(brief): old',
                'body': 'old body',
                'keys': [RW],
                'failures': [adv_failure],
            },
        }
        with (hp('gh_api', side_effect=[[], [], [],
                                        {'number': 12, 'html_url': 'https://example.org/pr/12',
                                         'head': {'sha': 'rebuilt_sha123'}}]) as adv_api,
              hp('remote_branch_sha', side_effect=['stale_head_sha', 'rebuilt_sha123']),
              hp('fetch_origin_main', return_value='advanced_main_sha'),
              hp('is_head_up_to_date', side_effect=[False, True]),
              hp('subprocess.run', return_value=subprocess.CompletedProcess(['git'], 0)) as mock_del_branch,
              hp('run') as mock_adv_run,
              hp('load_tree_blobs', return_value={'kindle-brief/sources.yaml': b'url: old\n'}),
              hp('run_healer_agent', return_value=plan) as mock_adv_agent,
              hp('commit_healer_changes', return_value='rebuilt_sha123') as mock_adv_commit,
              hp('verify_healed_commit',
                 return_value={'ok': True, 'replay_verified': True,
                               'replayed_targets': [RW], 'e2e_only_targets': []})):
            self.assertTrue(heal_from_health('owner/project', health, 'tok', adv_state, now=1766776300))
            self.assertNotIn('pending_pr', adv_state)
            self.assertEqual(adv_state['last_pr_head'], 'rebuilt_sha123')
            self.assertEqual(adv_state['last_pr_url'], 'https://example.org/pr/12')
            mock_adv_agent.assert_called_once()
            self.assertEqual(mock_adv_commit.call_args.args[0], 'advanced_main_sha')
            self.assertTrue(any(
                '--force-with-lease=refs/heads/fix/brief-old-stale1:stale_head_sha' in c.args[0]
                and ':refs/heads/fix/brief-old-stale1' in c.args[0]
                for c in mock_del_branch.call_args_list
            ))
            push_calls = [c.args for c in mock_adv_run.call_args_list if c.args[:2] == ('git', 'push')]
            self.assertEqual(len(push_calls), 1)
            self.assertIn('rebuilt_sha123:', push_calls[0][3])
            post_calls = [c for c in adv_api.call_args_list if c.kwargs.get('method') == 'POST']
            self.assertEqual(len(post_calls), 1)
            self.assertNotEqual(post_calls[0].kwargs['fields']['head'], 'fix/brief-old-stale1')

        # Main advancing during model execution / verification rebuilds and reverifies on the new base before pushing.
        mid_state = {'last_timestamp': '2026-12-25T19:00:00Z',
                     'streaks': {RW: 1}, 'cooldowns': {}}
        with (hp('gh_api', side_effect=[[], [],
                                        {'number': 13, 'html_url': 'https://example.org/pr/13',
                                         'head': {'sha': 'fresh_sha2'}}]),
              hp('remote_branch_sha', return_value='fresh_sha2'),
              hp('fetch_origin_main', side_effect=['main_v1', 'main_v2', 'main_v2', 'main_v2']),
              hp('is_head_up_to_date', return_value=True),
              hp('run') as mock_mid_run,
              hp('load_tree_blobs', return_value={'kindle-brief/sources.yaml': b'url: old\n'}),
              hp('run_healer_agent', return_value=plan) as mock_mid_agent,
              hp('commit_healer_changes', side_effect=['stale_sha1', 'fresh_sha2']) as mock_mid_commit,
              hp('verify_healed_commit',
                 return_value={'ok': True, 'replay_verified': True,
                               'replayed_targets': [RW],
                               'e2e_only_targets': []}) as mock_mid_verify):
            self.assertTrue(heal_from_health('owner/project', health, 'tok', mid_state, now=1766776400))
            mock_mid_agent.assert_called_once()
            self.assertEqual([c.args[0] for c in mock_mid_commit.call_args_list], ['main_v1', 'main_v2'])
            self.assertEqual(mock_mid_verify.call_count, 2)
            push_calls = [c.args for c in mock_mid_run.call_args_list if c.args[:2] == ('git', 'push')]
            self.assertEqual(len(push_calls), 1)
            self.assertIn('fresh_sha2:', push_calls[0][3])

        # Owner modifying the same file on main while healer ran defers instead of overwriting owner changes.
        conflict_state = {'last_timestamp': '2026-12-25T19:00:00Z', 'streaks': {'weather:bom': 1}, 'cooldowns': {}}
        conflict_health = {'timestamp': '2026-12-26T19:00:00Z', 'ok': True,
                           'failures': [{'key': 'weather:bom', 'kind': 'weather', 'source': 'bom',
                                         'error_class': 'error_perm'}]}
        overwrite_plan = {'fixable': True, 'summary': 'Rewrite fetch', 'pr_title': 'fix(brief): fetch',
                          'replacements': [], 'feed_url_updates': [],
                          'edits': [{'path': 'kindle-brief/brief/fetch.py', 'action': 'write',
                                     'old_text': '', 'new_text': 'healer_v1 = 1\n'}]}
        with (hp('gh_api', return_value=[]),
              hp('fetch_origin_main', side_effect=['main_v1', 'main_v2']),
              hp('load_tree_blobs',
                 side_effect=[{'kindle-brief/brief/fetch.py': b'v1 = 1\n'},
                              {'kindle-brief/brief/fetch.py': b'owner_fix = 2\n'}]),
              hp('run_healer_agent', return_value=overwrite_plan),
              hp('commit_healer_changes', return_value='stale_sha1') as mock_conf_commit,
              hp('verify_healed_commit',
                 return_value={'ok': True, 'replay_verified': True, 'replayed_targets': ['weather:bom'],
                               'e2e_only_targets': []}),
              hp('run') as mock_conf_run):
            self.assertTrue(heal_from_health('owner/project', conflict_health, 'tok', conflict_state, now=1766776450))
            self.assertEqual(mock_conf_commit.call_count, 1)
            self.assertFalse(any(c.args[:2] == ('git', 'push') for c in mock_conf_run.call_args_list))
            self.assertEqual([f['key'] for f in conflict_state['deferred_failures']], ['weather:bom'])

        # URL-valued feed name, URL-valued section ID, URL templates, and malformed summary URLs are safely redacted.
        from scripts.brief_healer import format_diagnostic_line, redact_display_label, slugify
        url_sec = 'https://sec.test/private-sec?tok=SECSECRET88'
        url_feed_key = f'feed:{url_sec}:https://private.test/sub-path/rss?access=TOPSECRET99'
        url_diag = {'key': url_feed_key, 'kind': 'feed',
                    'source': 'https://private.test/sub-path/rss?access=TOPSECRET99',
                    'section': url_sec, 'error_class': 'HTTPStatusError', 'status_code': 403, 'streak': 2}
        ctx_tpl = build_healer_context({
            'kindle-brief/sources.yaml': b'title: Brief\nsections: []\n',
            'tests/test_suite.py': (
                b'u = f"http://localhost:{port}/feed"\n'
                b's = f"http://user:TPLPASS@localhost:{port}/feed?api_key=TPLKEY"\n'
            ),
        }, [url_diag])
        self.assertIn('http://localhost:{port}/feed', ctx_tpl)
        self.assertIn('<redacted-url>', ctx_tpl)
        self.assertNotIn('TPLPASS', ctx_tpl)
        self.assertNotIn('TPLKEY', ctx_tpl)
        self.assertIn('<redacted-url>', redact_display_label('See http://host:{bad}/path'))
        for rendered in (format_diagnostic_line(url_diag), slugify([url_feed_key]), ctx_tpl):
            for secret in ('sub-path', 'TOPSECRET99', 'private-sec', 'SECSECRET88'):
                self.assertNotIn(secret, rendered)
        url_state = {'last_timestamp': '2026-12-25T19:00:00Z', 'streaks': {url_feed_key: 1}, 'cooldowns': {}}
        url_health = {'timestamp': '2026-12-26T19:00:00Z', 'ok': True, 'failures': [url_diag]}
        with (hp('gh_api', return_value=[]),
              hp('fetch_origin_main', return_value='base_sha'),
              hp('load_tree_blobs', return_value={'kindle-brief/sources.yaml': b'title: Brief\nsections: []\n'}),
              hp('run_healer_agent',
                 return_value={'fixable': False, 'summary': 'Broken http://host:{bad}/x', 'pr_title': 'x',
                               'replacements': [], 'feed_url_updates': [], 'edits': []}),
              hp('notify_owner', return_value=True) as mock_url_alert):
            self.assertTrue(heal_from_health('owner/project', url_health, 'tok', url_state, now=1766776470))
            alert_text = mock_url_alert.call_args.args[1] + ' ' + mock_url_alert.call_args.args[2]
            for secret in ('sub-path', 'TOPSECRET99', 'private-sec', 'SECSECRET88'):
                self.assertNotIn(secret, alert_text)
            self.assertIn('<redacted-url>', alert_text)

        # POST /pulls race: preflight SHA matches, but owner pushes before POST returns a different head SHA.
        post_race_state = {
            'last_timestamp': '2026-12-26T20:00:00Z', 'streaks': {'weather:bom': 2}, 'cooldowns': {},
            'pending_pr': {'branch': 'fix/brief-postrace', 'head': 'verified_sha', 'title': 't',
                           'body': 'verified', 'keys': ['weather:bom']},
        }
        with (hp('gh_api', side_effect=[[], {'number': 42, 'html_url': 'https://example.org/pr/42',
                                             'head': {'sha': 'owner_newer_sha'}}, {}]) as pr_api,
              hp('remote_branch_sha', return_value='verified_sha'),
              hp('fetch_origin_main', return_value='main_sha'),
              hp('is_head_up_to_date', return_value=True),
              hp('notify_owner', return_value=True) as pr_alert,
              hp('run') as pr_run):
            from scripts.brief_healer import publish_pending_pr
            self.assertEqual(publish_pending_pr('owner/project', 'tok', post_race_state, 1766776490), 'cleared')
            self.assertNotIn('pending_pr', post_race_state)
            self.assertNotIn('last_pr_head', post_race_state)
            self.assertNotIn('weather:bom', post_race_state['cooldowns'])
            patch_calls = [c for c in pr_api.call_args_list if c.kwargs.get('method') == 'PATCH']
            self.assertEqual(len(patch_calls), 1)
            self.assertIn('withdrawn', patch_calls[0].kwargs['fields']['body'].lower())
            pr_alert.assert_called_once()
            self.assertFalse(any(c.args[:2] == ('git', 'push') for c in pr_run.call_args_list))

        # Ancestry error (git merge-base exit 128) preserves pending_pr and NEVER deletes the verified remote branch.
        err128_state = {
            'last_timestamp': '2026-12-26T20:00:00Z', 'streaks': {'weather:bom': 2}, 'cooldowns': {},
            'pending_pr': {'branch': 'fix/brief-err128', 'head': 'verified_sha', 'title': 't',
                           'body': 'b', 'keys': ['weather:bom'], 'pushed': True},
        }
        with (hp('gh_api', return_value=[]),
              hp('remote_branch_sha', return_value='verified_sha'),
              hp('fetch_origin_main', return_value='main_sha'),
              hp('subprocess.run', side_effect=[
                  subprocess.CompletedProcess(['git'], 0),
                  subprocess.CompletedProcess(['git'], 128),
              ]) as mock_128):
            from scripts.brief_healer import publish_pending_pr
            self.assertEqual(publish_pending_pr('owner/project', 'tok', err128_state, 1766776495), 'failed')
            self.assertIn('pending_pr', err128_state)
            self.assertFalse(any('push' in c.args[0] for c in mock_128.call_args_list))

        # Interruption (BaseException) after git push and before POST /pulls completes reconciles on restart (1 AI, 1 push).
        with tempfile.TemporaryDirectory() as tmp:
            hp_f, sp_f = Path(tmp) / 'health.json', Path(tmp) / 'state.json'
            hp_f.write_text(json.dumps(health))
            sp_f.write_text(json.dumps({'last_timestamp': '2026-12-25T19:00:00Z', 'streaks': {RW: 1}, 'cooldowns': {}}))
            with (hp('gh_api', side_effect=[[], [], KeyboardInterrupt('killed mid-POST'),
                                            [], {'number': 55, 'html_url': 'https://example.org/pr/55',
                                                 'head': {'sha': 'crash_sha'}}]),
                  hp('remote_branch_sha', return_value='crash_sha'),
                  hp('fetch_origin_main', return_value='base_sha'),
                  hp('is_head_up_to_date', return_value=True),
                  hp('load_tree_blobs', return_value={'kindle-brief/sources.yaml': b'url: old\n'}),
                  hp('run_healer_agent', return_value=plan) as crash_agent,
                  hp('commit_healer_changes', return_value='crash_sha'),
                  hp('verify_healed_commit', return_value={'ok': True, 'replay_verified': True,
                                                           'replayed_targets': [RW], 'e2e_only_targets': []}),
                  hp('run') as crash_run):
                with self.assertRaises(KeyboardInterrupt):
                    heal_once('owner/project', 'tok', hp_f, sp_f, min_streak=2)
                mid_saved = json.loads(sp_f.read_text())
                self.assertEqual(mid_saved['pending_pr']['head'], 'crash_sha')
                self.assertTrue(mid_saved['pending_pr']['pushed'])
                # Restart reconciles remote ref & opens PR without re-running model or pushing again.
                heal_once('owner/project', 'tok', hp_f, sp_f, min_streak=2)
                done_saved = json.loads(sp_f.read_text())
                self.assertNotIn('pending_pr', done_saved)
                self.assertEqual(done_saved['last_pr_url'], 'https://example.org/pr/55')
                self.assertEqual(crash_agent.call_count, 1)
                self.assertEqual(sum(1 for c in crash_run.call_args_list if c.args[:2] == ('git', 'push')), 1)

        # Permanently deleted remote branch clears pending_pr cleanly.
        stale_state = {'last_timestamp': '2026-12-26T20:00:00Z', 'streaks': {}, 'cooldowns': {},
                       'pending_pr': {'branch': 'fix/brief-gone', 'head': 'abc', 'title': 't', 'body': 'b', 'keys': []}}
        with (hp('gh_api', return_value=[]),
              hp('remote_branch_sha', return_value='')):
            self.assertTrue(heal_from_health('owner/project', smtp_health, 'tok', stale_state, now=1766775700))
            self.assertNotIn('pending_pr', stale_state)

        # Diverged remote branch SHA refuses to POST a PR and alerts the owner.
        div_state = {'last_timestamp': '2026-12-26T20:00:00Z', 'streaks': {}, 'cooldowns': {},
                     'pending_pr': {'branch': 'fix/brief-moved', 'head': 'verified_sha', 'title': 't', 'body': 'b',
                                    'keys': ['weather:bom']}}
        with (hp('gh_api', side_effect=[[], {'number': 11}]) as api,
              hp('remote_branch_sha', return_value='other_unverified_sha')):
            self.assertTrue(heal_from_health('owner/project', smtp_health, 'tok', div_state, now=1766775710))
            self.assertNotIn('pending_pr', div_state)
            self.assertEqual(div_state['cooldowns']['weather:bom'], 1766775710)
            self.assertFalse(any(c.args[0].endswith('/pulls') and c.kwargs.get('method') == 'POST'
                                 for c in api.call_args_list))

        # Already-closed PR for verified head reconciles cleanly even when a new report has the same active failure.
        closed_state = {'last_timestamp': '2026-12-26T20:00:00Z', 'streaks': {'weather:bom': 1}, 'cooldowns': {},
                        'pending_pr': {'branch': 'fix/brief-closed', 'head': 'verified_sha', 'title': 't', 'body': 'b',
                                       'keys': ['weather:bom']}}
        active_bom_health = {'timestamp': '2026-12-27T19:00:00Z', 'ok': True,
                             'failures': [{'key': 'weather:bom', 'kind': 'weather', 'source': 'bom',
                                           'error_class': 'error_perm'}]}
        closed_pr = [{'state': 'closed', 'html_url': 'https://example.org/pr/8', 'head': {'sha': 'verified_sha'}}]
        with (hp('gh_api', return_value=closed_pr) as api,
              hp('run_healer_agent') as mock_closed_agent):
            self.assertTrue(heal_from_health('owner/project', active_bom_health, 'tok', closed_state, now=1766775720))
            self.assertNotIn('pending_pr', closed_state)
            self.assertEqual(closed_state['last_pr_url'], 'https://example.org/pr/8')
            self.assertEqual(closed_state['cooldowns']['weather:bom'], 1766775720)
            mock_closed_agent.assert_not_called()
            self.assertEqual(api.call_count, 1)

        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(['git', 'init', '-q', tmp], check=True)
            subprocess.run(['git', '-C', tmp, 'config', 'user.name', 'Test'], check=True)
            subprocess.run(['git', '-C', tmp, 'config', 'user.email', 'test@example.org'], check=True)
            (Path(tmp) / 'kindle-brief').mkdir()
            (Path(tmp) / 'kindle-brief/sources.yaml').write_text('url: old\n')
            subprocess.run(['git', '-C', tmp, 'add', '.'], check=True)
            subprocess.run(['git', '-C', tmp, 'commit', '-q', '-m', 'base'], check=True)
            base = subprocess.check_output(['git', '-C', tmp, 'rev-parse', 'HEAD'], text=True).strip()
            with patch.dict(os.environ, GIT_DIR=str(Path(tmp) / '.git'), GIT_WORK_TREE=tmp):
                new_head = commit_healer_changes(
                    base, {'kindle-brief/sources.yaml': b'url: new\n'}, [], 'fix(brief): update url')
                blob = subprocess.check_output(['git', 'show', f'{new_head}:kindle-brief/sources.yaml'], text=True)
                self.assertEqual(blob, 'url: new\n')

        # Real-git race regression: concurrent owner push to stale pending branch rejects lease delete and preserves work.
        with tempfile.TemporaryDirectory() as tmp:
            bare, clone = Path(tmp) / 'origin.git', Path(tmp) / 'work'
            subprocess.run(['git', 'init', '--bare', '-q', str(bare)], check=True)
            subprocess.run(['git', 'clone', '-q', str(bare), str(clone)], check=True)
            g = lambda *a: subprocess.run(['git', '-C', str(clone), *a], check=True)  # noqa: E731
            g('config', 'user.name', 'Test')
            g('config', 'user.email', 'test@example.org')
            (clone / 'a.txt').write_text('v1\n')
            g('add', '.')
            g('commit', '-q', '-m', 'm1')
            g('branch', '-M', 'main')
            g('push', '-q', 'origin', 'main')
            g('checkout', '-q', '-b', 'fix/brief-race')
            (clone / 'a.txt').write_text('healer\n')
            g('commit', '-q', '-am', 'h1')
            h1 = subprocess.check_output(['git', '-C', str(clone), 'rev-parse', 'HEAD'], text=True).strip()
            g('push', '-q', 'origin', 'fix/brief-race')
            (clone / 'a.txt').write_text('owner-work\n')
            g('commit', '-q', '-am', 'h2')
            h2 = subprocess.check_output(['git', '-C', str(clone), 'rev-parse', 'HEAD'], text=True).strip()
            g('push', '-q', 'origin', 'fix/brief-race')
            g('checkout', '-q', 'main')
            (clone / 'b.txt').write_text('m2\n')
            g('add', '.')
            g('commit', '-q', '-m', 'm2')
            g('push', '-q', 'origin', 'main')
            race_state = {
                'last_timestamp': '2026-12-26T20:00:00Z', 'streaks': {'weather:bom': 2}, 'cooldowns': {},
                'pending_pr': {
                    'branch': 'fix/brief-race', 'head': h1, 'title': 't', 'body': 'b',
                    'keys': ['weather:bom'],
                    'failures': [{'key': 'weather:bom', 'kind': 'weather', 'source': 'bom', 'error_class': 'E'}],
                },
            }
            orig_cwd = os.getcwd()
            try:
                os.chdir(clone)
                from scripts.brief_healer import publish_pending_pr, remote_branch_sha
                real_remote_sha = remote_branch_sha
                calls = {'n': 0}

                def raced_sha(br):
                    calls['n'] += 1
                    return h1 if calls['n'] == 1 else real_remote_sha(br)

                with (hp('gh_api', side_effect=[[], {'number': 99}]),
                      hp('remote_branch_sha', side_effect=raced_sha)):
                    status = publish_pending_pr('owner/project', 'tok', race_state, 1766776500)
                self.assertEqual(status, 'cleared')
                self.assertNotIn('pending_pr', race_state)
                self.assertEqual(race_state['cooldowns']['weather:bom'], 1766776500)
                # Remote branch MUST still exist at owner's newer commit h2 (not deleted!).
                self.assertEqual(real_remote_sha('fix/brief-race'), h2)
            finally:
                os.chdir(orig_cwd)
