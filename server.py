import json
import os
import socket
import threading
import webbrowser
import sqlite3
import unicodedata
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get('SCORE_DB', str(ROOT / 'scores.sqlite3')))
COUNTRIES = set(json.loads((ROOT / 'countries.json').read_text(encoding='utf-8')))
STATIC = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/index.html': ('index.html', 'text/html; charset=utf-8'),
    '/rank.html': ('rank.html', 'text/html; charset=utf-8'),
    '/manifest.webmanifest': ('manifest.webmanifest', 'application/manifest+json'),
    '/icon-192.png': ('icon-192.png', 'image/png'),
    '/icon-512.png': ('icon-512.png', 'image/png'),
    '/apple-touch-icon.png': ('apple-touch-icon.png', 'image/png'),
    '/icon.svg': ('icon.svg', 'image/svg+xml'),
    '/sw.js': ('sw.js', 'text/javascript; charset=utf-8'),
}

def name_key(name):
    return unicodedata.normalize('NFKC', name.strip()).casefold()

@contextmanager
def connect():
    db = sqlite3.connect(DB, timeout=10)
    try:
        with db:
            yield db
    finally:
        db.close()

def save_score(db, name, score, combo, country=''):
    key = country + ':' + name_key(name)
    # Associate a legacy record with the country when that player returns.
    legacy = db.execute('SELECT score,max_combo FROM leaderboard WHERE name_key=? AND country=""', (name_key(name),)).fetchone()
    if legacy and not country:
        key = name_key(name)
    if country and legacy:
        score, combo = max(score, legacy[0]), max(combo, legacy[1])
        db.execute('DELETE FROM leaderboard WHERE name_key=? AND country=""', (name_key(name),))
    db.execute('''INSERT INTO leaderboard(name_key,name,score,max_combo,country) VALUES(?,?,?,?,?)
        ON CONFLICT(name_key) DO UPDATE SET name=excluded.name,
        score=MAX(leaderboard.score,excluded.score),
        max_combo=MAX(leaderboard.max_combo,excluded.max_combo)''',
        (key, name, score, combo, country))

def initialize():
    with connect() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='leaderboard'").fetchone()
        db.execute('CREATE TABLE IF NOT EXISTS leaderboard (name_key TEXT PRIMARY KEY, name TEXT NOT NULL, score INTEGER NOT NULL, max_combo INTEGER NOT NULL, country TEXT NOT NULL DEFAULT "")')
        if 'country' not in {row[1] for row in db.execute('PRAGMA table_info(leaderboard)')}:
            db.execute('ALTER TABLE leaderboard ADD COLUMN country TEXT NOT NULL DEFAULT ""')
        if not exists and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scores'").fetchone():
            for name, score in db.execute('SELECT name,score FROM scores').fetchall():
                if name.strip():
                    save_score(db, name, score, 0)

class Handler(BaseHTTPRequestHandler):
    def send_body(self, status, content_type, body):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        if self.path.startswith('/api/'):
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, value):
        self.send_body(status, 'application/json; charset=utf-8', json.dumps(value, ensure_ascii=False).encode('utf-8'))

    def do_OPTIONS(self):
        if not urlsplit(self.path).path.startswith('/api/'):
            self.send_json(404, {'error': 'Not found'})
            return
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Access-Control-Max-Age', '86400')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        request = urlsplit(self.path)
        path = request.path
        if path == '/api/leaderboard':
            country = parse_qs(request.query).get('country', [None])[0]
            if country is not None and country not in COUNTRIES:
                self.send_json(400, {'error': 'Invalid country'})
                return
            try:
                offset = int(parse_qs(request.query).get('offset', ['0'])[0])
                if not 0 <= offset <= 1000000000:
                    raise ValueError()
            except ValueError:
                self.send_json(400, {'error': 'Invalid offset'})
                return
            with connect() as db:
                query = 'SELECT name,score,max_combo,country FROM leaderboard'
                args = ()
                if country:
                    query += ' WHERE country=?'
                    args = (country,)
                rows = db.execute(query + ' ORDER BY score DESC,max_combo DESC,name ASC,name_key ASC LIMIT 50 OFFSET ?', args + (offset,)).fetchall()
            self.send_json(200, [{'name': n, 'score': s, 'maxCombo': c, 'country': k} for n, s, c, k in rows])
        elif path in STATIC:
            filename, content_type = STATIC[path]
            self.send_body(200, content_type, (ROOT / filename).read_bytes())
        else:
            self.send_json(404, {'error': 'Not found'})

    def do_POST(self):
        if urlsplit(self.path).path != '/api/score':
            self.send_json(404, {'error': 'Not found'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 2048:
                raise ValueError()
            data = json.loads(self.rfile.read(length))
            name = str(data['name']).strip()[:16]
            country = data.get('country', '')
            score, combo = data['score'], data.get('maxCombo', 0)
            if not name or any(ord(ch) < 32 for ch in name) or (country != '' and country not in COUNTRIES) or type(score) is not int or not 0 < score <= 1000000000 or type(combo) is not int or not 0 <= combo <= min(score, 1000000):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            self.send_json(400, {'error': 'Invalid score'})
            return
        with connect() as db:
            save_score(db, name, score, combo, country)
        self.send_json(200, {'ok': True})

if __name__ == '__main__':
    initialize()
    port = int(os.environ.get('PORT', '8000'))
    server = ThreadingHTTPServer(('0.0.0.0', port), Handler)
    print(f'PC: http://localhost:{port}/', flush=True)
    addresses = set()
    try:
        addresses.update(info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET))
    except OSError:
        pass
    for address in sorted(addresses):
        if not address.startswith('127.'):
            print(f'Telefon (ayni Wi-Fi): http://{address}:{port}/', flush=True)
    print('Bu pencere acik kalmali. Kapatinca ortak siralama durur.', flush=True)
    if os.environ.get('OPEN_GAME') == '1':
        threading.Thread(target=webbrowser.open, args=(f'http://localhost:{port}/',), daemon=True).start()
    server.serve_forever()

