"""Automatically revise blocked pull requests up to a bounded retry limit, then escalate."""

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

RECIPE = 'scripts/checks.Dockerfile'
BUILD_INPUTS = (RECIPE, 'kindle-brief/pyproject.toml', 'kindle-brief/uv.lock')
TRUSTED_PATHS = (
    *BUILD_INPUTS,
    'scripts/submit.py',
    'scripts/publish.py',
    'scripts/review_worker.py',
    'scripts/revision_worker.py',
)
DEFAULT_MODEL = 'agy'
DEFAULT_MAX_ATTEMPTS = 2
MAX_FEEDBACK_CHARS = 4000
SAFE_GIT_FLAGS = ('-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false')


def output(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def run(*args, **kwargs):
    subprocess.run(args, check=True, text=True, **kwargs)


def config_dir():
    return Path(os.environ.get('REVIEW_CONFIG_DIR', str(Path.home() / '.config/kindle-suite')))


def load_token(token_path=None):
    token = os.environ.get('GH_TOKEN', '').strip()
    if token:
        return token
    path = Path(token_path) if token_path else Path(
        os.environ.get('REVIEW_GITHUB_TOKEN_FILE', str(config_dir() / 'github-token')))
    if not path.is_file():
        raise SystemExit(f'Missing GitHub token file: {path}')
    token = path.read_text(encoding='utf-8').strip()
    if not token:
        raise SystemExit(f'Empty GitHub token file: {path}')
    return token


def gh_env(token):
    env = dict(os.environ)
    env['GH_TOKEN'] = token
    return env


def gh_api(path, token, paginate=False, method='GET', fields=None):
    args = ['gh', 'api']
    if paginate:
        args.extend(['--paginate', '--slurp'])
    if method != 'GET':
        args.extend(['-X', method])
    args.append(path)
    if fields is not None:
        args.extend(['--input', '-'])
        return json.loads(output(*args, env=gh_env(token), input=json.dumps(fields)))
    return json.loads(output(*args, env=gh_env(token)))


def resolve_repo():
    if os.environ.get('REVIEW_REPO'):
        return os.environ['REVIEW_REPO'].strip()
    url = output('git', 'remote', 'get-url', 'origin')
    match = re.search(r'github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$', url)
    if not match:
        raise SystemExit(f'Cannot determine GitHub repository from origin: {url}')
    return match.group(1)


def load_state(state_path):
    if not state_path.is_file():
        return {}
    return json.loads(state_path.read_text(encoding='utf-8'))


def save_state(state_path, state):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=state_path.parent, delete=False, encoding='utf-8') as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write('\n')
        temp_name = handle.name
    os.replace(temp_name, state_path)


def is_trusted_path(path):
    parts = Path(path).parts
    return ('.git' in parts or path.startswith('.github/workflows/') or path in TRUSTED_PATHS)


def has_trusted_changes(paths_bytes):
    return any(
        is_trusted_path(path)
        for path in paths_bytes.decode('utf-8', errors='replace').split('\0') if path
    )


def require_regular_tree(head):
    entries = subprocess.check_output(['git', 'ls-tree', '-rz', head])
    for entry in entries.split(b'\0'):
        if not entry:
            continue
        metadata, path = entry.split(b'\t', 1)
        mode, _, _ = metadata.split()
        if mode not in (b'100644', b'100755'):
            raise ValueError(f'Non-regular entry in tree: {path.decode("utf-8", errors="replace")}')


def latest_bot_review(pages, head):
    latest = None
    for page in pages:
        for review in page:
            if (review.get('user', {}).get('login') == 'github-actions[bot]'
                    and review.get('commit_id') == head
                    and review.get('state') in ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED')):
                latest = review
    return latest


def agy_revision_settings(workdir):
    root = str(Path(workdir).resolve())
    denied_roots = (
        '/home/', '/Users/', '/etc/', '/proc/', '/var/', '/root/',
        '/opt/', '/srv/', '/usr/', '/bin/', '/sbin/', '/lib/',
        '/dev/', '/sys/', '/run/', '/boot/', '/mnt/', '/media/',
    )
    deny = [
        'command(*)',
        'read_url(*)',
        'execute_url(*)',
        'download_url(*)',
        'mcp(*)',
        f'read_file({root}/.git)',
        f'write_file({root}/.git)',
        f'read_file({root}/.git/)',
        f'write_file({root}/.git/)',
    ]
    for prefix in denied_roots:
        deny.append(f'read_file({prefix})')
        deny.append(f'write_file({prefix})')
    return json.dumps({
        'permissions': {
            'allow': [
                f'read_file({root}/)',
                f'write_file({root}/)',
            ],
            'ask': [],
            'deny': deny,
        },
    })


def snapshot(head, archive, *paths):
    entries = subprocess.check_output(['git', 'ls-tree', '-rz', head, '--', *paths])
    with tarfile.open(fileobj=archive, mode='w') as tar:
        for entry in entries.split(b'\0'):
            if not entry:
                continue
            metadata, path = entry.split(b'\t', 1)
            mode, _, oid = metadata.split()
            if mode not in (b'100644', b'100755'):
                raise ValueError(f'Cannot test a non-regular entry: {path!r}')
            info = tarfile.TarInfo(path.decode())
            info.mode = int(mode, 8) & 0o777
            with tempfile.TemporaryFile() as blob:
                subprocess.run(['git', 'cat-file', 'blob', oid], stdout=blob, check=True)
                info.size = blob.tell()
                blob.seek(0)
                tar.addfile(info, blob)


def extract_clean_tree(head, dest):
    entries = subprocess.check_output(['git', 'ls-tree', '-rz', head])
    baseline = {}
    root = Path(dest)
    for entry in entries.split(b'\0'):
        if not entry:
            continue
        metadata, raw_path = entry.split(b'\t', 1)
        mode, _, oid = metadata.split()
        rel = raw_path.decode('utf-8')
        if mode not in (b'100644', b'100755'):
            raise ValueError(f'Non-regular entry in tree: {rel}')
        data = subprocess.check_output(['git', 'cat-file', 'blob', oid])
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(int(mode, 8) & 0o777)
        baseline[rel] = data
    return baseline


def collect_sandbox_changes(sandbox_dir, baseline):
    root = Path(sandbox_dir)
    current = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        for name in list(dirnames):
            full = Path(dirpath) / name
            rel = str(rel_dir / name) if rel_dir != Path('.') else name
            if name == '.git' or full.is_symlink():
                raise ValueError(f'Revision agent created forbidden directory or symlink: {rel}')
        for name in filenames:
            full = Path(dirpath) / name
            rel = str(rel_dir / name) if rel_dir != Path('.') else name
            if full.is_symlink() or not full.is_file():
                raise ValueError(f'Revision agent created non-regular file: {rel}')
            current[rel] = full.read_bytes()
    updated = {}
    deleted = []
    for rel, data in current.items():
        if rel not in baseline or baseline[rel] != data:
            if is_trusted_path(rel):
                raise ValueError(f'Revision agent attempted to modify trusted path: {rel}')
            if b'\0' in data:
                raise ValueError(f'Revision agent wrote binary content: {rel}')
            updated[rel] = data
    for rel in baseline:
        if rel not in current:
            if is_trusted_path(rel):
                raise ValueError(f'Revision agent attempted to delete trusted path: {rel}')
            deleted.append(rel)
    if not updated and not deleted:
        raise ValueError('Revision agent produced no file changes.')
    return updated, deleted


def offline_test(image, archive, timeout=900):
    name = 'kindle-revise-test-' + uuid.uuid4().hex
    proxies = ('HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'FTP_PROXY', 'ALL_PROXY')
    clear = [f'--env={var}=' for proxy in proxies for var in (proxy, proxy.lower())]
    try:
        result = subprocess.run(
            ['docker', 'run', '--name', name, '--network=none', '-i', *clear, image],
            stdin=archive, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            tail = (result.stdout + '\n' + result.stderr).strip()[-1500:]
            raise RuntimeError(f'Isolated E2E checks failed (exit {result.returncode}):\n{tail}')
    finally:
        subprocess.run(['docker', 'rm', '-f', name], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def isolated_check(base, head):
    with tempfile.TemporaryFile() as context:
        snapshot(base, context, *BUILD_INPUTS)
        context.seek(0)
        image = output('docker', 'build', '-q', '-f', RECIPE, '-', stdin=context)
    with tempfile.TemporaryFile() as archive:
        snapshot(head, archive)
        archive.seek(0)
        offline_test(image, archive)


def post_comment(repo, number, body, token):
    gh_api(f'repos/{repo}/issues/{number}/comments', token, method='POST', fields={'body': body})


def run_revision_agent(workdir, feedback, models=None):
    prompt = (
        'You are a bounded revision agent for Kindle Suite. The independent cold reviewer requested '
        'changes on this pull request. Edit ONLY the repository files inside the current workspace '
        'needed to fix the blocking defects described below. Do NOT touch .github/workflows/, '
        'scripts/submit.py, scripts/publish.py, scripts/review_worker.py, scripts/revision_worker.py, '
        'scripts/checks.Dockerfile, kindle-brief/pyproject.toml, or kindle-brief/uv.lock. '
        'Do NOT run shell commands, do NOT create binary files or symlinks, and do NOT access '
        'anything outside the workspace.\n\n'
        '=== COLD REVIEW FEEDBACK ===\n'
        + feedback[:MAX_FEEDBACK_CHARS]
    )
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'LANG', 'TMPDIR') if k in os.environ}
    raw_models = models or os.environ.get('REVISION_MODEL', DEFAULT_MODEL)
    candidates = [m.strip() for m in (raw_models.split(',') if isinstance(raw_models, str) else raw_models)
                  if m.strip()]
    if not candidates:
        candidates = [DEFAULT_MODEL]
    errors = []
    for chosen in candidates:
        if chosen != 'agy' and not chosen.startswith('agy:'):
            errors.append(f'{chosen}: unsupported unisolated revision backend')
            continue
        try:
            model = chosen.split(':', 1)[1].strip() if ':' in chosen else ''
            args = ['agy', '-p', prompt, '--no-server', '--disable-slash-commands',
                    '--settings', agy_revision_settings(workdir),
                    '--print-timeout', '240s', '--output-format', 'json']
            if model:
                args.extend(['--model', model])
            output(*args, cwd=workdir, env=env, timeout=270)
            return chosen
        except Exception as exc:
            errors.append(f'{chosen}: {exc}')
    raise RuntimeError('All revision models failed: ' + '; '.join(errors))


def commit_validated_changes(base, head, updated, deleted, message):
    worktree = tempfile.mkdtemp(prefix='kindle-revise-git-')
    try:
        run('git', *SAFE_GIT_FLAGS, 'worktree', 'add', '--detach', '--quiet', worktree, head)
        root = Path(worktree)
        for rel, data in updated.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        for rel in deleted:
            target = root / rel
            if target.exists():
                target.unlink()
        touched = sorted(set(updated) | set(deleted))
        run('git', *SAFE_GIT_FLAGS, '-C', worktree, 'add', '-A', '--', *touched)
        run('git', *SAFE_GIT_FLAGS, '-C', worktree, 'commit', '-m', message)
        new_head = output('git', *SAFE_GIT_FLAGS, '-C', worktree, 'rev-parse', 'HEAD')
        final_paths = subprocess.check_output(
            ['git', *SAFE_GIT_FLAGS, 'diff', '--no-renames', '--name-only', '-z', base, new_head])
        if has_trusted_changes(final_paths):
            raise ValueError('Revision commit modified trusted paths.')
        return new_head
    finally:
        subprocess.run(['git', *SAFE_GIT_FLAGS, 'worktree', 'remove', '--force', worktree],
                       check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(worktree, ignore_errors=True)


def revise_pr(repo, pr, token, state, max_attempts=DEFAULT_MAX_ATTEMPTS):
    if pr.get('state') != 'open' or pr.get('base', {}).get('ref') != 'main':
        return False
    if (pr.get('head', {}).get('repo') or {}).get('full_name') != repo:
        return False
    branch = pr.get('head', {}).get('ref', '')
    if not branch or branch == 'main':
        return False
    number = int(pr['number'])
    base = pr['base']['sha']
    head = pr['head']['sha']
    key = str(number)
    entry = state.get(key, {'attempts': 0, 'last_head': '', 'escalated': False})
    if entry.get('last_head') == head:
        return False
    pages = gh_api(f'repos/{repo}/pulls/{number}/reviews?per_page=100', token, paginate=True)
    review = latest_bot_review(pages, head)
    if not review or review.get('state') != 'CHANGES_REQUESTED':
        return False
    owner = repo.split('/')[0]
    run('git', 'fetch', '--quiet', 'origin', f'refs/pull/{number}/head')
    run('git', 'merge-base', '--is-ancestor', base, head)
    changed_paths = subprocess.check_output(['git', 'diff', '--no-renames', '--name-only', '-z', base, head])
    if has_trusted_changes(changed_paths):
        post_comment(
            repo, number,
            f'@{owner} Automatic revision skipped because this pull request modifies trusted '
            'workflow or review files. Please revise manually or close the pull request.',
            token,
        )
        state[key] = {**entry, 'last_head': head, 'escalated': True, 'updated_at': int(time.time())}
        return True
    numstat = subprocess.check_output(
        ['git', 'diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--numstat', '-z', base, head])
    if any(row.startswith(b'-\t-\t') for row in numstat.split(b'\0')):
        post_comment(
            repo, number,
            f'@{owner} Automatic revision skipped because this pull request contains binary changes. '
            'Please revise manually or close the pull request.',
            token,
        )
        state[key] = {**entry, 'last_head': head, 'escalated': True, 'updated_at': int(time.time())}
        return True
    try:
        require_regular_tree(head)
    except ValueError as exc:
        post_comment(
            repo, number,
            f'@{owner} Automatic revision skipped: {exc}. Please revise manually or close the pull request.',
            token,
        )
        state[key] = {**entry, 'last_head': head, 'escalated': True, 'updated_at': int(time.time())}
        return True
    attempts = int(entry.get('attempts', 0))
    if attempts >= max_attempts:
        post_comment(
            repo, number,
            f'@{owner} Automatic revision limit ({max_attempts}) reached and the pull request is still '
            'blocked. Please decide whether to revise manually or close the pull request.',
            token,
        )
        state[key] = {**entry, 'last_head': head, 'escalated': True, 'updated_at': int(time.time())}
        return True
    next_attempt = attempts + 1
    sandbox = tempfile.mkdtemp(prefix='kindle-revise-sandbox-')
    try:
        baseline = extract_clean_tree(head, sandbox)
        run_revision_agent(sandbox, review.get('body', ''))
        updated, deleted = collect_sandbox_changes(sandbox, baseline)
        new_head = commit_validated_changes(
            base, head, updated, deleted,
            f'fix: address cold review feedback (attempt {next_attempt}/{max_attempts})',
        )
        isolated_check(base, new_head)
        run('git', 'push', 'origin', f'{new_head}:refs/heads/{branch}')
        post_comment(
            repo, number,
            f'Automatic revision attempt {next_attempt}/{max_attempts} pushed `{new_head[:7]}` '
            'after passing isolated E2E checks. Waiting for fresh cold review.',
            token,
        )
        state[key] = {
            'attempts': next_attempt,
            'last_head': head,
            'pushed_head': new_head,
            'escalated': False,
            'updated_at': int(time.time()),
        }
        return True
    except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        escalate = next_attempt >= max_attempts
        msg = f'Automatic revision attempt {next_attempt}/{max_attempts} failed: {str(exc)[:1000]}'
        if escalate:
            msg = f'@{owner} {msg}\n\nAutomatic revision limit reached. Please revise manually or close.'
        post_comment(repo, number, msg, token)
        state[key] = {
            'attempts': next_attempt,
            'last_head': head if escalate else entry.get('last_head', ''),
            'escalated': escalate,
            'updated_at': int(time.time()),
        }
        return True
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def revise_once(repo, token, state_path, max_attempts=DEFAULT_MAX_ATTEMPTS):
    run('git', 'fetch', '--quiet', 'origin', 'main')
    pulls = gh_api(f'repos/{repo}/pulls?state=open&base=main&per_page=100', token)
    state = load_state(state_path)
    changed = False
    errors = []
    for pr in pulls:
        try:
            if revise_pr(repo, pr, token, state, max_attempts=max_attempts):
                changed = True
                save_state(state_path, state)
        except Exception as exc:
            errors.append(f"PR #{pr.get('number')}: {exc}")
    if changed:
        save_state(state_path, state)
    if errors:
        raise SystemExit('\n'.join(errors))


def main():
    if not sys.flags.isolated or sys.argv[0] != '-':
        raise SystemExit('Run revision_worker.py from origin/main via python3 -I -.')
    token = load_token()
    repo = resolve_repo()
    max_attempts = int(os.environ.get('REVISION_MAX_ATTEMPTS', str(DEFAULT_MAX_ATTEMPTS)))
    lock_path = Path(os.environ.get('REVISION_LOCK_FILE', str(config_dir() / 'revision-worker.lock')))
    state_path = Path(os.environ.get('REVISION_STATE_FILE', str(config_dir() / 'revisions.json')))
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, 'w', encoding='utf-8') as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        revise_once(repo, token, state_path, max_attempts=max_attempts)


if __name__ == '__main__':
    main()
