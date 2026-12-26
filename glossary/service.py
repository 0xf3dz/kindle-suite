"""Single-reader definition service. Bind only to loopback behind a TLS proxy."""

import hmac
import json
import re
import sqlite3
import subprocess
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer

from . import model


def validate(data):
    if not isinstance(data, dict) or not isinstance(data.get('refresh', False), bool):
        raise ValueError('Invalid request')
    for name, limit in [('book', 64), ('title', 1024), ('author', 1024), ('term', 128), ('context', 1500)]:
        field = data.get(name)
        if not isinstance(field, str) or len(field) > limit or '\0' in field:
            raise ValueError('Invalid field')
        field.encode('utf-8')
    if not re.fullmatch('[a-f0-9]{64}', data['book']) or not data['term'].strip() or not data['term'].isprintable():
        raise ValueError('Invalid book or term')


class Definitions:
    def __init__(self, db):
        self.db = db
        db.execute('CREATE TABLE IF NOT EXISTS definitions (book TEXT, term TEXT, definition TEXT NOT NULL, '
                   'PRIMARY KEY(book, term))')

    def lookup(self, data):
        key = data['book'], data['term'].strip()
        if not data.get('refresh'):
            row = self.db.execute('SELECT definition FROM definitions WHERE book=? AND term=?', key).fetchone()
            if row:
                return row[0]
        # Do not replace a usable definition until Glimmer returns a valid response.
        answer = model.define(data['title'], data['author'], key[1], data['context'])
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO definitions VALUES (?, ?, ?)', (*key, answer))
        return answer


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def do_POST(self):
        if self.path != '/define':
            return self.send_error(404)
        auth = self.headers.get('Authorization', '')
        if not hmac.compare_digest(auth.encode(), self.server.authorization):
            return self.send_error(401)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 32768 or 'Transfer-Encoding' in self.headers:
                return self.send_error(413)
            data = json.loads(self.rfile.read(size))
            validate(data)
        except (ValueError, RecursionError):
            return self.send_error(400)
        try:
            answer = self.server.definitions.lookup(data)
        except (OSError, ValueError, subprocess.SubprocessError, sqlite3.Error):
            return self.send_error(503)
        body = json.dumps({'definition': answer}, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(port, token, database):
    # Serialize requests, so simultaneous misses cannot charge for the same word twice.
    with closing(sqlite3.connect(database)) as db, HTTPServer(('127.0.0.1', port), Handler) as server:
        server.definitions = Definitions(db)
        server.authorization = ('Bearer ' + token).encode()
        server.serve_forever()
