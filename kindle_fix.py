"""Keep every EPUB in BookOrbit ready for Send to Kindle.

Every INTERVAL seconds, asks BookOrbit's API for the files in each writable
library and runs the Kindle fixes on any EPUB it has not seen at its current
size. Files are fixed in place, so BookOrbit keeps the same book and file
records and its library watcher picks up the change.

A book that only has a MOBI or AZW3 (CONVERT_FORMATS) gets an EPUB made next
to it by kindle-sender's ebook-native-convert. The original is kept, and BookOrbit adds
the EPUB to the same book when it scans the folder.
"""

import json
import logging
import os
import subprocess  # nosec B404
import time
import urllib.error
import urllib.request

from epub_fix import fix_epub

log = logging.getLogger('kindle-fix')

URL = os.environ.get('BOOKORBIT_URL', 'http://app:3000').rstrip('/')
KEY_FILE = os.environ.get('BOOKORBIT_KEY_FILE', '/config/apikey')
BOOKS_DIR = os.path.realpath(os.environ.get('BOOKS_DIR', '/books'))
STATE_FILE = os.environ.get('STATE_FILE', '/state/state.json')
INTERVAL = float(os.environ.get('INTERVAL', '300'))
LANGUAGE = os.environ.get('DEFAULT_LANGUAGE', 'en')
DRY_RUN = os.environ.get('DRY_RUN', 'true').strip().lower() not in ('false', '0', 'no', 'off')
CONVERT_FORMATS = {f.strip().lower() for f in os.environ.get('CONVERT_FORMATS', 'mobi,azw3,azw').split(',') if f.strip()}
CONVERTER = os.environ.get('CONVERTER', 'ebook-native-convert')
CONVERT_TIMEOUT = 900
PAGE_SIZE = 200
HEARTBEAT = os.path.join(os.path.dirname(STATE_FILE), 'heartbeat')  # touched after each good pass


class BookOrbit:
    def __init__(self, url, key):
        self.url = url
        self.key = key

    def call(self, method, path, body=None):
        req = urllib.request.Request(
            f'{self.url}/api/v1{path}', method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={'X-API-Key': self.key, 'Content-Type': 'application/json', 'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)

    def library_files(self):
        """Yield (book id, file id, format, size) for every file in every writable library."""
        for library in self.call('GET', '/libraries'):
            if library.get('readOnly'):
                continue
            page = 0
            while True:
                res = self.call('POST', f'/libraries/{int(library["id"])}/books',
                                {'pagination': {'page': page, 'size': PAGE_SIZE}})
                for book in res['items']:
                    for f in book.get('files', []):
                        yield int(book['id']), str(f['id']), str(f.get('format') or '').lower(), f.get('sizeBytes')
                page += 1
                if not res['items'] or page * PAGE_SIZE >= res['total']:
                    break

    def epub_files(self):
        """Yield (book id, file id, size) for every EPUB in every writable library."""
        return ((b, f, size) for b, f, fmt, size in self.library_files() if fmt == 'epub')

    def file_paths(self, book_id):
        book = self.call('GET', f'/books/{int(book_id)}')
        return {str(f['id']): f.get('absolutePath') for f in book.get('files', [])}


def inside_books(path):
    real = os.path.realpath(path)
    return real if os.path.commonpath([real, BOOKS_DIR]) == BOOKS_DIR and os.path.isfile(real) else None


def fix_file(path, dry_run):
    """Fix one EPUB in place, keeping its permissions. Returns True if it needed fixing."""
    mode = os.stat(path).st_mode & 0o7777
    changes = fix_epub(path, default_lang=LANGUAGE, dry_run=dry_run)
    if changes and dry_run:
        log.info('would fix %s: %s', path, '; '.join(changes))
    elif changes:
        os.chmod(path, mode)
        log.info('fixed %s: %s', path, '; '.join(changes))
    return bool(changes)


def convert_file(path, dry_run):
    """Make an EPUB next to a MOBI/AZW3. Returns the new path, or None when nothing was made."""
    stem = os.path.splitext(path)[0]
    dest = stem + '.epub'
    if os.path.exists(dest):
        return None  # made on an earlier pass; BookOrbit has not picked it up yet
    if dry_run:
        log.info('would convert %s to EPUB', path)
        return dest
    folder, name = os.path.split(stem)
    tmp = os.path.join(folder, f'.{name}.converting.epub')  # hidden, so BookOrbit ignores it until done
    try:
        subprocess.run([CONVERTER, path, tmp], check=True, timeout=CONVERT_TIMEOUT,  # nosec B603
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        fix_epub(tmp, default_lang=LANGUAGE)
        os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        os.replace(tmp, dest)
    except Exception as e:  # noqa: BLE001 - one bad file must not stop the sweep
        err = getattr(e, 'stderr', None)
        log.warning('could not convert %s: %s', path, err.decode(errors='replace').strip()[-300:] if err else e)
        return None
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    log.info('converted %s to EPUB', path)
    return dest


def run_pass(api, state, dry_run=False):
    """One sweep of the library; returns True when the state changed.

    The state maps file id to the size last checked. A file that needed fixing in a dry run
    is stored as "pending:<size>", so it is reported once and fixed once DRY_RUN is off.
    MOBI/AZW3 files are tracked the same way, so a failed conversion is retried only when
    the file changes.
    """
    seen, todo, formats = {}, {}, {}
    for book_id, file_id, fmt, size in api.library_files():
        formats.setdefault(book_id, {})[file_id] = fmt
        if fmt != 'epub' and fmt not in CONVERT_FORMATS:
            continue
        seen[file_id] = size
        if state.get(file_id) != size and not (dry_run and state.get(file_id) == f'pending:{size}'):
            todo.setdefault(book_id, []).append(file_id)

    for book_id, file_ids in todo.items():
        paths = api.file_paths(book_id)
        has_epub = 'epub' in formats[book_id].values()
        for file_id in file_ids:
            path = inside_books(paths.get(file_id) or '')
            if not path:
                log.warning('file %s of book %s is not under %s; skipped', file_id, book_id, BOOKS_DIR)
                state[file_id] = seen[file_id]
                continue
            if formats[book_id][file_id] != 'epub':
                made = None if has_epub else convert_file(path, dry_run)
                has_epub = has_epub or bool(made)
                state[file_id] = f'pending:{seen[file_id]}' if made and dry_run else seen[file_id]
                continue
            try:
                fixed = fix_file(path, dry_run)
            except Exception as e:  # noqa: BLE001 - one broken book must not stop the sweep
                log.warning('could not fix %s: %s', path, e)
                fixed = False
            if fixed and dry_run:
                state[file_id] = f'pending:{seen[file_id]}'
            elif fixed:
                # BookOrbit reports the new size once it has rescanned; until then the file is
                # rechecked, finds nothing to do and settles on whatever size BookOrbit shows.
                state[file_id] = os.path.getsize(path)
            else:
                state[file_id] = seen[file_id]

    gone = set(state) - set(seen)
    for file_id in gone:
        del state[file_id]
    return bool(todo or gone)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


NO_KEY = ('No BookOrbit API key. Make one in BookOrbit under Settings, API keys, '
          'then set BOOKORBIT_API_KEY in your compose file (or put it in %s).')


def read_key():
    key = os.environ.get('BOOKORBIT_API_KEY', '').strip()
    if not key:
        try:
            with open(KEY_FILE) as f:
                key = f.read().strip()
        except OSError:
            pass
    if not key:
        raise SystemExit(NO_KEY % KEY_FILE)
    return key


def drop_root():
    """When started as root (the Unraid way), own the state folder, then run as PUID:PGID."""
    if os.getuid() != 0:
        return
    uid, gid = int(os.environ.get('PUID', '1000')), int(os.environ.get('PGID', '1000'))
    state_dir = os.path.dirname(STATE_FILE)
    os.makedirs(state_dir, exist_ok=True)
    os.chown(state_dir, uid, gid)  # files inside are created after the drop, so they are ours
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    drop_root()
    api = BookOrbit(URL, read_key())
    state = load_state()
    log.info('watching %s every %ss%s', URL, int(INTERVAL),
             ' (dry run: only reporting; set DRY_RUN=false to fix)' if DRY_RUN else '')
    while True:
        try:
            if run_pass(api, state, DRY_RUN):
                save_state(state)
            with open(HEARTBEAT, 'w') as f:
                f.write(str(int(time.time())))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                log.error('BookOrbit rejected the API key (HTTP %s). Check BOOKORBIT_API_KEY; '
                          'the key needs access to your libraries.', e.code)
            else:
                log.warning('pass failed: %s', e)
        except Exception as e:  # noqa: BLE001 - BookOrbit restarting or unreachable: retry next round
            log.warning('pass failed: %s', e)
        time.sleep(INTERVAL)


if __name__ == '__main__':
    main()
