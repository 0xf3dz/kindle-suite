"""Run only from main. Never fetch or execute pull request code here."""

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path


def verify(key, receipt, signature):
    with tempfile.TemporaryDirectory() as directory:
        allowed = Path(directory) / 'allowed'
        allowed.write_text('reviewer ' + key.strip() + '\n')
        sig = Path(directory) / 'signature'
        sig.write_text(signature.strip() + '\n')
        subprocess.run(['ssh-keygen', '-Y', 'verify', '-f', allowed, '-I', 'reviewer',
                        '-n', 'kindle-suite-review', '-s', sig], input=receipt, text=True, check=True)
    return json.loads(receipt)


def api(path, **fields):
    args = ['gh', 'api', 'repos/' + os.environ['GITHUB_REPOSITORY'] + '/' + path]
    if fields:
        args.extend(['--input', '-'])
    return json.loads(subprocess.check_output(args, text=True, input=json.dumps(fields)))


def validate(result, repo, pr):
    head = pr['head']['sha']
    if (result['repo'] != repo or pr['state'] != 'open' or pr['base']['ref'] != 'main'
            or pr['head']['repo']['full_name'] != repo or head != result['head']
            or pr['base']['sha'] != result['base'] or result['decision'] not in ('APPROVE', 'REQUEST_CHANGES')):
        raise SystemExit('Invalid or stale review. Submit the current revision.')


def publish(number, result, pages):
    head = result['head']
    marker = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    approve = result['decision'] == 'APPROVE'
    expected = 'APPROVED' if approve else 'CHANGES_REQUESTED'
    review = None
    for page in pages:
        for previous in page:
            if (previous['user']['login'] != 'github-actions[bot]' or previous['commit_id'] != head
                    or previous['state'] not in ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED')):
                continue
            if previous['state'] != expected or not previous['body'].startswith(f'<!-- {marker} -->'):
                raise SystemExit('Conflicting or dismissed verdict. Submit a new revision.')
            review = previous
    if review is None:
        body = f"<!-- {marker} -->\nCold review of `{head}` after isolated end-to-end tests.\n\n"
        if not approve:
            owner = result['repo'].split('/')[0]
            body += (f"@{owner} The merge is blocked. Please decide whether the agent should "
                     "revise this change or close the pull request.\n\n")
        review = api(f'pulls/{number}/reviews', event=result['decision'], commit_id=head,
                     body=body + result['reason'])
    api(f'statuses/{head}', state='success' if approve else 'failure', context='Cold review',
        description='Approved' if approve else 'Changes requested', target_url=review['html_url'])


def main():
    result = verify(os.environ['PUBLIC_KEY'], os.environ['RECEIPT'], os.environ['SIGNATURE'])
    number = int(result['pr'])
    pr = api(f'pulls/{number}')
    validate(result, os.environ['GITHUB_REPOSITORY'], pr)
    reviews = subprocess.check_output(
        ['gh', 'api', '--paginate', '--slurp',
         f"repos/{result['repo']}/pulls/{number}/reviews?per_page=100"], text=True)
    publish(number, result, json.loads(reviews))


if __name__ == '__main__':
    main()
