import errno
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


class WorkflowAndContainerBoundaryTests(unittest.TestCase):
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

    def test_checks_yml_docs_fast_path_and_symlink_safe_staging(self):
        wf = yaml.safe_load((Path(__file__).resolve().parents[1] / '.github/workflows/checks.yml').read_text())
        self.assertEqual(wf['jobs']['suite']['permissions'], {'contents': 'read', 'packages': 'read'})
        self.assertIn("github.event_name != 'pull_request'", wf['jobs']['publish-image']['if'])
        self.assertIn('refs/heads/main', wf['jobs']['publish-image']['if'])
        detect_step = next(s for s in wf['jobs']['suite']['steps'] if s.get('name') == 'Detect docs-only pull request')
        stage_step = next(s for s in wf['jobs']['suite']['steps'] if s.get('name') == 'Stage minimal Docker build context')
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, out_ok, out_bad = Path(tmp) / 'repo', Path(tmp) / 'ok', Path(tmp) / 'bad'
            gh_out = Path(tmp) / 'gh_output'
            repo_dir.mkdir()
            subprocess.run(['git', 'init', '-q', str(repo_dir)], check=True)
            subprocess.run(['git', '-C', str(repo_dir), 'config', 'user.name', 'Test'], check=True)
            subprocess.run(['git', '-C', str(repo_dir), 'config', 'user.email', 'test@example.org'], check=True)
            (repo_dir / 'scripts').mkdir()
            (repo_dir / 'kindle-brief').mkdir()
            (repo_dir / 'scripts/checks.Dockerfile').write_text('FROM scratch\n')
            (repo_dir / 'kindle-brief/pyproject.toml').write_text('[project]\nname="x"\n')
            (repo_dir / 'kindle-brief/uv.lock').write_text('version = 1\n')
            (repo_dir / 'README.md').write_text('# v1\n')
            subprocess.run(['git', '-C', str(repo_dir), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(repo_dir), 'commit', '-q', '-m', 'regular'], check=True)
            base_sha = subprocess.check_output(['git', '-C', str(repo_dir), 'rev-parse', 'HEAD'], text=True).strip()
            res_ok = subprocess.run(
                ['sh', '-ec', stage_step['run']],
                cwd=repo_dir,
                env={**os.environ, 'CHECKS_CTX_DIR': str(out_ok), 'GITHUB_OUTPUT': str(gh_out),
                     'GITHUB_REPOSITORY': '0xf3dz/kindle-suite'},
                capture_output=True, text=True,
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            self.assertEqual((out_ok / 'kindle-brief/pyproject.toml').read_text(), '[project]\nname="x"\n')
            self.assertRegex(gh_out.read_text(), r'image=ghcr\.io/0xf3dz/kindle-suite/checks:[0-9a-f]{12}')
            for rel_path, expected in (
                ('README.md', 'docs_only=true'),
                ('AGENTS.md', 'docs_only=false'),
                ('.github/notes.md', 'docs_only=false'),
                ('scripts/notes.md', 'docs_only=false'),
                ('ops/notes.md', 'docs_only=false'),
                ('app.py', 'docs_only=false'),
            ):
                subprocess.run(['git', '-C', str(repo_dir), 'reset', '--hard', '-q', base_sha], check=True)
                subprocess.run(['git', '-C', str(repo_dir), 'clean', '-fdq'], check=True)
                target = repo_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('updated\n')
                subprocess.run(['git', '-C', str(repo_dir), 'add', rel_path], check=True)
                subprocess.run(['git', '-C', str(repo_dir), 'commit', '-q', '-m', f'edit {rel_path}'], check=True)
                gh_out.write_text('')
                det = subprocess.run(
                    ['sh', '-ec', detect_step['run']],
                    cwd=repo_dir,
                    env={**os.environ, 'BASE_SHA': base_sha, 'GITHUB_OUTPUT': str(gh_out)},
                    capture_output=True, text=True,
                )
                self.assertEqual(det.returncode, 0, det.stderr)
                self.assertEqual(gh_out.read_text().strip(), expected, rel_path)
            subprocess.run(['git', '-C', str(repo_dir), 'reset', '--hard', '-q', base_sha], check=True)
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
