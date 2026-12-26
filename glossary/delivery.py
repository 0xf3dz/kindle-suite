"""Send fixed archive names over SSH. Never extract EPUB members on the reader."""

import json
import re
import secrets
import shlex
import subprocess
import tarfile
from io import BytesIO
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / 'koreader/bookglossary.koplugin'


def _transfer(host, script, files):
    stage = '.glossary-' + secrets.token_hex(12)
    command = f'''set -eu
cd /mnt/us
umask 077
stage={stage}
mkdir "$stage"
trap 'rm -rf "$stage"' EXIT
tar -xf - -C "$stage"
{script}'''
    with subprocess.Popen(['ssh', '-T', '-o', 'BatchMode=yes', '--', host, command], stdin=subprocess.PIPE) as process:
        with process.stdin, tarfile.open(fileobj=process.stdin, mode='w|', format=tarfile.USTAR_FORMAT) as archive:
            for name, source in files.items():
                if isinstance(source, Path):
                    with source.open('rb') as f:
                        info = archive.gettarinfo(fileobj=f, arcname=name)
                        if not info.isreg():
                            raise ValueError('Expected regular input file')
                        archive.addfile(info, f)
                else:
                    info = tarfile.TarInfo(name)
                    info.size = len(source)
                    archive.addfile(info, BytesIO(source))
        if process.wait():
            raise RuntimeError('Kindle transfer failed')


def install(host, config=None):
    files = {p.name: p for p in PLUGIN.glob('*.lua')}
    script = '''test -f koreader/reader.lua
mkdir -p koreader/plugins/bookglossary.koplugin koreader/settings
mv "$stage"/*.lua koreader/plugins/bookglossary.koplugin/'''
    if config:
        files['config'] = json.dumps(config).encode()
        script += '\nmv "$stage/config" koreader/settings/book_glossary.json'
    _transfer(host, script, files)


def send(host, path, seed):
    name = path.name
    if not re.fullmatch('[a-f0-9]{64}', seed['book']):
        raise ValueError('Invalid book digest')
    if any(c in '<>:"/\\|?*' or not c.isprintable() for c in name) or len((name + '.glossary.json').encode()) > 255:
        raise ValueError('Rename this EPUB for the Kindle filesystem')
    script = f'''test -f koreader/plugins/bookglossary.koplugin/main.lua || {{ echo 'Install the glossary plugin first.' >&2; exit 1; }}
mkdir -p books
book=books/{shlex.quote(name)}
expected={seed['book']}
actual=$(sha256sum "$stage/book")
test "${{actual%% *}}" = "$expected"
test ! -d "$book.glossary.json"
if test -e "$book"; then
    current=$(sha256sum "$book")
    test "${{current%% *}}" = "$expected" || {{ echo 'Another edition uses this filename.' >&2; exit 1; }}
fi
mv "$stage/seed" "$book.glossary.json"
if ! test -e "$book"; then mv "$stage/book" "$book"; fi'''
    _transfer(host, script, {'book': path, 'seed': json.dumps(seed, ensure_ascii=False).encode()})
