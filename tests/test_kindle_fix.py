"""Tests against a fake BookOrbit API, plus a fuzz test of the EPUB fixer."""

import json
import os
import random
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import kindle_fix  # noqa: E402
from epub_fix import fix_epub  # noqa: E402

KEY = 'test-key'
CONTAINER = ('<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
             '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
             '</rootfiles></container>')
OPF = ('<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
       '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>T</dc:title>'
       '<dc:language>{lang}</dc:language></metadata><manifest/><spine/></package>')
CHAPTER = '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Café</p></body></html>'


def build(path, lang='English'):
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip', zipfile.ZIP_STORED)
        zf.writestr('META-INF/container.xml', CONTAINER)
        zf.writestr('OEBPS/content.opf', OPF.format(lang=lang))
        zf.writestr('OEBPS/ch1.xhtml', CHAPTER)


class FakeBookOrbit(BaseHTTPRequestHandler):
    files = {}  # file id -> absolute path; book id is the file id

    def log_message(self, *args):
        pass

    def send(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorised(self):
        if self.headers.get('X-API-Key') != KEY:
            self.send({'message': 'no'}, 401)
            return False
        return True

    def do_GET(self):
        if not self.authorised():
            return
        if self.path == '/api/v1/libraries':
            return self.send([{'id': 1}, {'id': 2, 'readOnly': True}])
        file_id = int(self.path.rsplit('/', 1)[1])
        self.send({'id': file_id, 'files': [{'id': file_id, 'format': 'epub', 'absolutePath': self.files[file_id]}]})

    def do_POST(self):
        if not self.authorised():
            return
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        page, size = body['pagination']['page'], body['pagination']['size']
        if self.path == '/api/v1/libraries/2/books':
            raise AssertionError('read-only library must be skipped')
        ids = sorted(self.files)
        items = [{'id': i, 'files': [{'id': i, 'format': 'epub', 'sizeBytes': os.path.getsize(self.files[i])},
                                     {'id': 1000 + i, 'format': 'jpg'}]} for i in ids[page * size:(page + 1) * size]]
        self.send({'items': items, 'total': len(ids)})


class ServiceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(('127.0.0.1', 0), FakeBookOrbit)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.root = tempfile.mkdtemp()
        kindle_fix.BOOKS_DIR = os.path.realpath(self.root)
        kindle_fix.PAGE_SIZE = 2
        FakeBookOrbit.files = {}
        for i in range(1, 4):
            path = os.path.join(self.root, f'book{i}.epub')
            build(path, 'en' if i == 3 else 'English')
            os.chmod(path, 0o644)
            FakeBookOrbit.files[i] = path
        self.api = kindle_fix.BookOrbit(self.url, KEY)

    def opf(self, i):
        with zipfile.ZipFile(FakeBookOrbit.files[i]) as zf:
            return zf.read('OEBPS/content.opf').decode()

    def test_pages_through_all_books(self):
        self.assertEqual(sorted(f for _, f, _ in self.api.epub_files()), ['1', '2', '3'])

    def test_dry_run_reports_once_and_writes_nothing(self):
        before = {i: os.path.getsize(p) for i, p in FakeBookOrbit.files.items()}
        state = {}
        self.assertTrue(kindle_fix.run_pass(self.api, state, dry_run=True))
        self.assertEqual({i: os.path.getsize(p) for i, p in FakeBookOrbit.files.items()}, before)
        self.assertTrue(state['1'].startswith('pending:'))
        self.assertFalse(kindle_fix.run_pass(self.api, state, dry_run=True), 'nothing new to report')

    def test_fixes_then_leaves_alone(self):
        state = {}
        kindle_fix.run_pass(self.api, state, dry_run=True)
        self.assertTrue(kindle_fix.run_pass(self.api, state))
        self.assertIn('<dc:language>en</dc:language>', self.opf(1))
        self.assertEqual(os.stat(FakeBookOrbit.files[1]).st_mode & 0o777, 0o644)
        self.assertFalse(kindle_fix.run_pass(self.api, state), 'fixed files are not redone')

    def test_removed_files_leave_the_state(self):
        state = {}
        kindle_fix.run_pass(self.api, state)
        del FakeBookOrbit.files[2]
        kindle_fix.run_pass(self.api, state)
        self.assertNotIn('2', state)

    def test_path_outside_library_is_refused(self):
        outside = tempfile.mkdtemp()
        stray = os.path.join(outside, 'x.epub')
        build(stray)
        before = os.path.getsize(stray)
        FakeBookOrbit.files = {1: stray}
        kindle_fix.run_pass(self.api, {})
        self.assertEqual(os.path.getsize(stray), before)

    def test_wrong_key_raises(self):
        with self.assertRaises(kindle_fix.urllib.error.HTTPError) as ctx:
            kindle_fix.run_pass(kindle_fix.BookOrbit(self.url, 'wrong'), {})
        self.assertEqual(ctx.exception.code, 401)


class FuzzTest(unittest.TestCase):
    """Damaged EPUBs must fail cleanly and never be replaced by something broken."""

    def test_mutated_epubs(self):
        rng = random.Random(1234)
        good = os.path.join(tempfile.mkdtemp(), 'good.epub')
        build(good)
        with open(good, 'rb') as f:
            data = f.read()
        for _ in range(300):
            blob = bytearray(data)
            for _ in range(rng.randint(1, 20)):
                blob[rng.randrange(len(blob))] = rng.randrange(256)
            if rng.random() < 0.2:
                blob = blob[:rng.randrange(len(blob))]
            path = os.path.join(tempfile.mkdtemp(), 'f.epub')
            with open(path, 'wb') as f:
                f.write(blob)
            try:
                fix_epub(path)
            except Exception:  # noqa: BLE001 - any clean failure is fine
                with open(path, 'rb') as f:
                    self.assertEqual(f.read(), bytes(blob), 'a failed fix must leave the file untouched')
            else:
                with zipfile.ZipFile(path) as zf:
                    self.assertIsNone(zf.testzip())


if __name__ == '__main__':
    unittest.main()
