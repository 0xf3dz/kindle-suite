import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from glossary import delivery, model, service
from glossary import __main__ as cli


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'koreader').mkdir()
        (self.root / 'koreader/reader.lua').touch()
        self.path = self.root / "A 'book' $(touch injected).epub"
        self.path.write_bytes(b'edition one')
        self.seed = {'book': hashlib.sha256(self.path.read_bytes()).hexdigest(), 'entries': [{'term': 'Chat'}]}
        # Exercise the actual transfer stream and remote shell in a temporary user store, without SSH.
        run = subprocess.Popen

        def local(args, **kwargs):
            self.assertEqual(args[:-1], ['ssh', '-T', '-o', 'BatchMode=yes', '--', 'kindle'])
            script = args[-1].replace('cd /mnt/us\n', 'cd .\n')
            if not shutil.which('sha256sum'):
                script = 'sha256sum() { shasum -a 256 "$@"; }\n' + script
            return run(['sh', '-c', script], cwd=self.root, **kwargs)

        self.enterContext(patch.object(subprocess, 'Popen', local))

    def test_delivery_preserves_existing_edition_and_configuration(self):
        url = 'https://books.example.org/define'
        config = {'url': url, 'token': 'a' * 40}
        delivery.install('kindle', config)
        delivery.install('kindle')
        self.assertEqual(json.loads((self.root / 'koreader/settings/book_glossary.json').read_text()), config)
        delivery.send('kindle', self.path, self.seed)
        book = self.root / 'books' / self.path.name
        self.assertEqual(book.read_bytes(), self.path.read_bytes())
        self.assertFalse((self.root / 'injected').exists())
        sidecar = book.with_suffix('.epub.glossary.json')
        self.assertEqual(json.loads(sidecar.read_text()), self.seed)
        delivery.send('kindle', self.path, self.seed)
        self.path.write_bytes(b'edition two')
        with self.assertRaises(RuntimeError):
            delivery.send('kindle', self.path, self.seed)
        with self.assertRaises(RuntimeError):
            delivery.send('kindle', self.path, dict(self.seed, book=hashlib.sha256(b'edition two').hexdigest()))
        self.assertEqual(book.read_bytes(), b'edition one')
        self.assertEqual(json.loads(sidecar.read_text()), self.seed)
        self.assertFalse(list(self.root.glob('.glossary-*')))

    def test_reuse_glossary_after_rename(self):
        with patch.object(cli, 'OUTPUT', self.root), patch.object(cli.epub, 'build', return_value=self.seed) as build:
            cli.prepare(self.path)
            self.assertEqual(cli.prepare(self.path.rename(self.root / 'other.epub')), self.seed)
            self.assertEqual(build.call_count, 1)


class DefinitionTests(unittest.TestCase):
    data = dict(book='a' * 64, term='Chatsubo', title='Neuromancer', author='Gibson', context='the Chatsubo')

    def test_service_authorization_cache_and_failure(self):
        db = self.enterContext(closing(sqlite3.connect(':memory:', check_same_thread=False)))
        server = self.enterContext(HTTPServer(('127.0.0.1', 0), service.Handler))
        server.authorization = b'Bearer test'
        server.definitions = service.Definitions(db)
        worker = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)

        def post(status=200, auth='Bearer test', **fields):
            with closing(HTTPConnection(*server.server_address, timeout=2)) as conn:
                conn.request('POST', '/define', json.dumps(dict(self.data, **fields)), {'Authorization': auth})
                response = conn.getresponse()
                self.assertEqual(response.status, status)
                if status == 200:
                    return json.loads(response.read())['definition']

        with patch.object(model, 'define', side_effect=['A bar.', ValueError(), 'A pub.', 'Other book.']) as define:
            post(401, auth='Bearer wrong')
            post(400, context='x' * 1501)
            post(400, term='')
            post(400, refresh='yes')
            define.assert_not_called()
            self.assertEqual(post(), 'A bar.')
            self.assertEqual(post(context='a later chapter'), 'A bar.')
            self.assertEqual(define.call_count, 1)
            post(503, refresh=True)
            self.assertEqual(post(), 'A bar.')
            self.assertEqual(post(refresh=True), 'A pub.')
            self.assertEqual(post(), 'A pub.')
            self.assertEqual(post(book='b' * 64), 'Other book.')
            self.assertEqual(define.call_count, 4)

    def test_model_isolation_and_empty_definition(self):
        with patch.dict(os.environ, GLOSSARY_TOKEN='private'), patch.object(subprocess, 'run') as run:
            run.return_value.stdout = b'{"structured_output":{"definition":""}}'
            with self.assertRaises(ValueError):
                model.define('Book', 'Author', 'deck', 'untrusted passage')
            args, kwargs = run.call_args
            self.assertIn('--no-tools', args[0])
            self.assertNotIn('GLOSSARY_TOKEN', kwargs['env'])
            self.assertNotIn('untrusted passage', ' '.join(args[0]))
