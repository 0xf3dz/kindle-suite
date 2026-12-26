"""Book glossaries for KOReader. Run python3 -m glossary --help."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from . import delivery, epub, model, service

OUTPUT = Path(__file__).resolve().parents[1] / 'output/glossaries'


def prepare(path):
    if path.suffix.lower() != '.epub' or not path.is_file():
        raise ValueError('Select a regular EPUB file')
    OUTPUT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open('rb') as source:
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
    target = OUTPUT / (digest + '.json')
    if target.exists():
        seed = json.loads(target.read_text(encoding='utf-8'))
        if seed['book'] != digest or not seed['entries']:
            raise ValueError(f'Invalid cached glossary: {target}')
        print(f'Reuse {target}')
        return seed
    calls = 0

    def complete(prompt):
        nonlocal calls
        calls += 1
        print(f'Glimmer request {calls}', flush=True)
        return model.glossary_batch(prompt)

    seed = epub.build(path, complete, cache=OUTPUT / 'batches')
    if seed['book'] != digest:
        raise ValueError('EPUB changed during preparation')
    with tempfile.TemporaryDirectory(dir=OUTPUT) as temp:
        staged = Path(temp) / 'seed'
        staged.write_text(json.dumps(seed, ensure_ascii=False, indent=2), encoding='utf-8')
        staged.replace(target)
    print(f"{len(seed['entries'])} entries: {target}")
    return seed


def token():
    value = os.environ.get('GLOSSARY_TOKEN', '')
    if not re.fullmatch('[a-zA-Z0-9_-]{32,128}', value):
        raise ValueError('Set GLOSSARY_TOKEN to a random token of 32–128 URL-safe characters')
    return value


def main():
    parser = argparse.ArgumentParser(description='Prepare offline book glossaries with Muse Glimmer through omp.')
    commands = parser.add_subparsers(dest='action', required=True)
    for name, help_text in [('build', 'Generate a glossary without delivery'),
                            ('send', 'Generate a glossary and send both files to KOReader'),
                            ('install', 'Install the KOReader plugin over SSH')]:
        cmd = commands.add_parser(name, help=help_text)
        if name != 'install':
            cmd.add_argument('epub', type=Path)
        if name != 'build':
            cmd.add_argument('--host', default='kindle', help='SSH host alias')
        if name == 'install':
            cmd.add_argument('--url', help='HTTPS definition service URL; requires GLOSSARY_TOKEN')
    serve = commands.add_parser('serve', help='Start the loopback definition service')
    serve.add_argument('--port', type=int, default=8791)
    serve.add_argument('--database', type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == 'serve':
            service.serve(args.port, token(), args.database)
        elif args.action == 'install':
            config = None
            if args.url:
                url = urlsplit(args.url)
                if url.scheme != 'https' or not url.hostname or url.username is not None or url.query or url.fragment:
                    raise ValueError('Expected HTTPS endpoint without credentials, query or fragment')
                config = {'url': args.url, 'token': token()}
            delivery.install(args.host, config)
            print('Restart KOReader to load the plugin.')
        else:
            seed = prepare(args.epub)
            if args.action == 'send':
                delivery.send(args.host, args.epub, seed)
                print(f'Sent {args.epub.name} and its glossary to {args.host}.')
    except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.exit(1, f'Glossary: {exc}\n')


if __name__ == '__main__':
    main()
