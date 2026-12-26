"""Validate an exact local revision, push its branch, and open its pull request for VPS review."""

import json
import subprocess
import sys
import tarfile
import tempfile


def output(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def run(*args, **kwargs):
    subprocess.run(args, check=True, text=True, **kwargs)


def require_clean(head):
    if output('git', 'status', '--porcelain') or output('git', 'rev-parse', 'HEAD') != head:
        raise SystemExit('Commit all changes before submission. The tested revision must stay clean.')


def require_text(stats):
    if any(row.startswith(b'-\t-\t') for row in stats.split(b'\0')):
        raise SystemExit('Cannot review binary changes. Request manual review.')


RECIPE = 'scripts/checks.Dockerfile'
BUILD_INPUTS = (RECIPE, 'kindle-brief/pyproject.toml', 'kindle-brief/uv.lock')
TRUSTED_PATHS = (
    *BUILD_INPUTS,
    'scripts/submit.py',
    'scripts/publish.py',
    'scripts/review_worker.py',
    'scripts/revision_worker.py',
    'scripts/brief_healer.py',
)


def require_workflow_clearance(paths, approved, head):
    for path in paths.decode().split('\0'):
        if (path.startswith('.github/workflows/') or path in TRUSTED_PATHS) and approved != head:
            raise SystemExit(f'Owner clearance required before push: {path}')


def text_diff(base, head):
    args = ['git', 'diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--no-color', base, head]
    require_text(subprocess.check_output([*args, '--numstat', '-z']))
    diff = subprocess.check_output([*args, '--unified=12'])
    if len(diff) > 250000 or b'\0' in diff:
        raise SystemExit('Binary or oversized change. Split it or request manual review.')
    return diff.decode('utf-8')


def review_diff(base, head):
    diff = text_diff(base, head)
    if not diff:
        raise SystemExit('No changes to review.')
    # A push includes intermediate objects, even if later commits reverted them.
    for line in output('git', 'rev-list', '--parents', f'{base}..{head}').splitlines():
        commit, *parents = line.split()
        if not parents:
            raise SystemExit('Do not submit unrelated histories.')
        if (parents[0], commit) != (base, head):
            text_diff(parents[0], commit)
    return diff


def snapshot(head, archive, *paths):
    # git archive honours export-ignore and export-subst. Test the actual Git blobs.
    entries = subprocess.check_output(['git', 'ls-tree', '-rz', head, '--', *paths])
    with tarfile.open(fileobj=archive, mode='w') as tar:
        for entry in entries.split(b'\0'):
            if not entry:
                continue
            metadata, path = entry.split(b'\t', 1)
            mode, _, oid = metadata.split()
            if mode not in (b'100644', b'100755'):
                raise SystemExit(f'Cannot test a non-regular entry: {path!r}')
            info = tarfile.TarInfo(path.decode())
            info.mode = int(mode, 8) & 0o777
            with tempfile.TemporaryFile() as blob:
                subprocess.run(['git', 'cat-file', 'blob', oid], stdout=blob, check=True)
                info.size = blob.tell()
                blob.seek(0)
                tar.addfile(info, blob)


def tested_push(base, head, branch, cleared=False):
    require_clean(head)
    diff = review_diff(base, head)
    require_clean(head)
    run('git', 'push', 'origin', f'{head}:refs/heads/{branch}')
    return diff


def main():
    if not sys.flags.isolated or sys.argv[0] != '-':
        raise SystemExit('Run git submit from the trusted alias, not the working tree.')
    branch = output('git', 'branch', '--show-current')
    if not branch or branch == 'main':
        raise SystemExit('Use a short-lived branch from main.')
    base = output('git', 'rev-parse', 'origin/main')
    head = output('git', 'rev-parse', 'HEAD')
    if head == base:
        raise SystemExit('No changes since main.')
    run('git', 'merge-base', '--is-ancestor', base, head)
    paths = subprocess.check_output(['git', 'diff', '--no-renames', '--name-only', '-z', base, head])
    clearance = subprocess.run(['git', 'config', '--local', '--get', 'suite.workflowClearance'],
                               text=True, capture_output=True)
    require_workflow_clearance(paths, clearance.stdout.strip(), head)
    tested_push(base, head, branch, clearance.stdout.strip() == head)
    prs = json.loads(output('gh', 'pr', 'list', '--head', branch, '--base', 'main', '--json', 'number'))
    if not prs:
        run('gh', 'pr', 'create', '--base', 'main', '--head', branch, '--fill')
    pr = json.loads(output('gh', 'pr', 'view', branch, '--json', 'number,headRefOid,baseRefOid,url'))
    if (pr['baseRefOid'], pr['headRefOid']) != (base, head):
        raise SystemExit('PR changed. Update the branch and submit again.')
    print(pr['url'], flush=True)
    print('Submitted for VPS isolated E2E tests and cold review. Wait for Suite E2E and Cold review checks.')
    print('If the reviewer requests changes, stop and ask the owner for a decision before revising or closing.')


if __name__ == '__main__':
    main()
