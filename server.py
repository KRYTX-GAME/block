import json
import os
import re
import secrets
import socket
import threading
import time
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

# Online rooms (up to 5 players): everybody plays their own falling-block game
# for the chosen time (1-5 minutes); the highest score wins.
ROOM_MAX = 5
ROOM_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
ROOM_DURATIONS = (60, 120, 180, 240, 300)
ROOM_GRACE = 1.5
ROOM_SCORE_MAX = 100000000


class RoomError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def name_key(name):
    return unicodedata.normalize('NFKC', name.strip()).casefold()


def clean_player_id(value):
    value = str(value or '').strip().lower()
    return value if re.fullmatch(r'[a-z0-9_-]{8,40}', value) else ''


def rank_better_count(db, mode, score, combo, name, key):
    return db.execute('''SELECT COUNT(*) FROM leaderboard WHERE mode=? AND
        (score>? OR (score=? AND max_combo>?) OR (score=? AND max_combo=? AND (name<? OR (name=? AND name_key<?))))''',
        (mode, score, score, combo, score, combo, name, name, key)).fetchone()[0]


def clean_name(name, default='Oyuncu'):
    value = ''.join(ch for ch in str(name or '') if ord(ch) >= 32).strip()[:16]
    return value or default


def room_find(room, token):
    for index, player in enumerate(room['players']):
        if player['id'] == token:
            return index
    return -1


def new_room(code, token, name, duration):
    return {
        'code': code, 'host': token, 'status': 'lobby', 'seq': 1,
        'mode': 'classic', 'duration': duration, 'endsAt': 0,
        'players': [{'id': token, 'name': name, 'score': 0, 'active': True}],
        'winner': None, 'updated': time.time(),
    }


def room_finish(room):
    room['status'] = 'finished'
    active = [p for p in room['players'] if p.get('active', True)] or room['players']
    top = max((p['score'] for p in active), default=0)
    leaders = [p['id'] for p in active if p['score'] == top]
    room['winner'] = leaders[0] if len(leaders) == 1 else 'draw'


def room_check(room, now):
    if room['status'] == 'playing' and now >= room['endsAt'] + ROOM_GRACE:
        room_finish(room)
        return True
    return False


room_lock = threading.Lock()


def room_handle(handler, action, data):
    with room_lock:
        now = time.time()
        if action == 'create':
            name = clean_name(data.get('name'))
            duration = data.get('duration', 60)
            if duration not in ROOM_DURATIONS:
                duration = 60
            handler.room_purge()
            code = ''
            for _ in range(12):
                code = ''.join(secrets.choice(ROOM_ALPHABET) for _ in range(4))
                if not handler.room_load(code):
                    break
            else:
                raise RoomError('Oda oluşturulamadı, tekrar dene', 503)
            token = secrets.token_hex(8)
            room = new_room(code, token, name, duration)
            handler.room_save(code, room)
            return {'ok': True, 'code': code, 'token': token, 'state': room, 'now': now}
        code = str(data.get('code', '')).strip().upper()
        token = str(data.get('token', ''))
        if not re.fullmatch(r'[A-Z0-9]{4}', code or ''):
            raise RoomError('Oda kodu geçersiz', 404)
        room = handler.room_load(code)
        if not room:
            raise RoomError('Oda bulunamadı', 404)
        if action == 'join':
            if room['status'] != 'lobby':
                raise RoomError('Bu odada oyun başladı')
            if len(room['players']) >= ROOM_MAX:
                raise RoomError('Oda dolu (en fazla 5 kişi)')
            token = secrets.token_hex(8)
            room['players'].append({'id': token, 'name': clean_name(data.get('name')), 'score': 0, 'active': True})
            room['seq'] += 1
            room['updated'] = now
            handler.room_save(code, room)
            return {'ok': True, 'code': code, 'token': token, 'state': room, 'now': now}
        index = room_find(room, token)
        if index < 0:
            raise RoomError('Bu odada değilsin', 403)
        finished_now = room_check(room, now)
        if action == 'state':
            if finished_now:
                handler.room_save(code, room)
            return {'ok': True, 'state': room, 'now': now}
        if action == 'mode':
            if room['host'] != token:
                raise RoomError('Oyun türünü sadece oda sahibi seçer', 403)
            if room['status'] != 'lobby':
                raise RoomError('Oyun türü sadece bekleme odasında değişir')
            mode = data.get('mode')
            if mode not in ('classic', 'fall'):
                raise RoomError('Geçersiz oyun türü')
            room['mode'] = mode
            room['seq'] += 1
            room['updated'] = now
            handler.room_save(code, room)
            return {'ok': True, 'state': room, 'now': now}
        if action == 'duration':
            if room['host'] != token:
                raise RoomError('Süreyi sadece oda sahibi seçer', 403)
            if room['status'] != 'lobby':
                raise RoomError('Süre sadece bekleme odasında değişir')
            duration = data.get('duration')
            if duration not in ROOM_DURATIONS:
                raise RoomError('Süre 1-5 dakika olmalı')
            room['duration'] = duration
            room['seq'] += 1
            room['updated'] = now
            handler.room_save(code, room)
            return {'ok': True, 'state': room, 'now': now}
        if action == 'start':
            if room['host'] != token:
                raise RoomError('Sadece oda sahibi başlatabilir', 403)
            active = [p for p in room['players'] if p.get('active', True)]
            if room['status'] == 'lobby' and len(active) < 2:
                raise RoomError('Başlamak için en az 2 oyuncu gerek')
            if not active:
                raise RoomError('Oyuncu kalmadı')
            room['status'] = 'playing'
            room['winner'] = None
            room['endsAt'] = now + room['duration']
            for player in room['players']:
                player['score'] = 0
            room['seq'] += 1
            room['updated'] = now
            handler.room_save(code, room)
            return {'ok': True, 'state': room, 'now': now}
        if action == 'score':
            if room['status'] != 'playing' or not room['players'][index].get('active', True):
                return {'ok': True, 'state': room, 'now': now}
            if now > room['endsAt'] + ROOM_GRACE:
                if not finished_now:
                    room_finish(room)
                    handler.room_save(code, room)
                return {'ok': True, 'state': room, 'now': now}
            value = data.get('score')
            if type(value) is not int or value < 0 or value > ROOM_SCORE_MAX:
                raise RoomError('Geçersiz skor')
            if value > room['players'][index]['score']:
                room['players'][index]['score'] = value
                room['seq'] += 1
                room['updated'] = now
                handler.room_save(code, room)
            return {'ok': True, 'state': room, 'now': now}
        if action == 'leave':
            if room['status'] == 'lobby':
                room['players'].pop(index)
                if not room['players']:
                    handler.room_delete(code)
                    return {'ok': True, 'now': now}
                if room['host'] == token:
                    room['host'] = room['players'][0]['id']
            else:
                room['players'][index]['active'] = False
                active = [p for p in room['players'] if p.get('active', True)]
                if not active:
                    handler.room_delete(code)
                    return {'ok': True, 'now': now}
                if room['host'] == token:
                    room['host'] = active[0]['id']
                if room['status'] == 'playing' and len(active) < 2:
                    room_finish(room)
            room['seq'] += 1
            room['updated'] = now
            handler.room_save(code, room)
            return {'ok': True, 'now': now}
        raise RoomError('Bilinmeyen işlem', 404)


@contextmanager
def connect():
    db = sqlite3.connect(DB, timeout=10)
    try:
        with db:
            yield db
    finally:
        db.close()


ALLOWED_MODES = ('classic', 'fall', 'timedClassic', 'timedFall')
def save_score(db, name, score, combo, country='', mode='classic', player_id=''):
    if mode not in ALLOWED_MODES:
        mode = 'classic'
    pid = clean_player_id(player_id)
    if pid:
        key = mode + ':id:' + pid
        # First score with a device id: claim the old name-based record once, so the
        # player keeps their score when they rename later.
        if not db.execute('SELECT 1 FROM leaderboard WHERE name_key=?', (key,)).fetchone():
            for old in (mode + ':' + country + ':' + name_key(name), country + ':' + name_key(name), name_key(name)):
                legacy = db.execute('SELECT score,max_combo FROM leaderboard WHERE name_key=?', (old,)).fetchone()
                if legacy:
                    score, combo = max(score, legacy[0]), max(combo, legacy[1])
                    db.execute('DELETE FROM leaderboard WHERE name_key=?', (old,))
                    break
        db.execute('''INSERT INTO leaderboard(name_key,name,score,max_combo,country,mode,player_id) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(name_key) DO UPDATE SET name=excluded.name,
            score=MAX(leaderboard.score,excluded.score),
            max_combo=MAX(leaderboard.max_combo,excluded.max_combo),
            country=excluded.country, mode=excluded.mode, player_id=excluded.player_id''',
            (key, name, score, combo, country, mode, pid))
        return
    key = mode + ':' + country + ':' + name_key(name)
    # Merge with any legacy record for the same player/country.
    legacy_key = country + ':' + name_key(name)
    legacy = db.execute('SELECT score,max_combo FROM leaderboard WHERE name_key=?', (legacy_key,)).fetchone()
    if legacy:
        score, combo = max(score, legacy[0]), max(combo, legacy[1])
        db.execute('DELETE FROM leaderboard WHERE name_key=?', (legacy_key,))
    legacy2 = db.execute('SELECT score,max_combo FROM leaderboard WHERE name_key=?', (name_key(name),)).fetchone()
    if legacy2:
        score, combo = max(score, legacy2[0]), max(combo, legacy2[1])
        db.execute('DELETE FROM leaderboard WHERE name_key=?', (name_key(name),))
    db.execute('''INSERT INTO leaderboard(name_key,name,score,max_combo,country,mode) VALUES(?,?,?,?,?,?)
        ON CONFLICT(name_key) DO UPDATE SET name=excluded.name,
        score=MAX(leaderboard.score,excluded.score),
        max_combo=MAX(leaderboard.max_combo,excluded.max_combo),
        country=excluded.country, mode=excluded.mode''',
        (key, name, score, combo, country, mode))


def initialize():
    with connect() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='leaderboard'").fetchone()
        db.execute('CREATE TABLE IF NOT EXISTS leaderboard (name_key TEXT PRIMARY KEY, name TEXT NOT NULL, score INTEGER NOT NULL, max_combo INTEGER NOT NULL, country TEXT NOT NULL DEFAULT "", mode TEXT NOT NULL DEFAULT "classic")')
        db.execute('CREATE TABLE IF NOT EXISTS rooms (code TEXT PRIMARY KEY, state TEXT NOT NULL, updated REAL NOT NULL)')
        cols = {row[1] for row in db.execute('PRAGMA table_info(leaderboard)')}
        if 'country' not in cols:
            db.execute('ALTER TABLE leaderboard ADD COLUMN country TEXT NOT NULL DEFAULT ""')
            cols.add('country')
        if 'mode' not in cols:
            db.execute('ALTER TABLE leaderboard ADD COLUMN mode TEXT NOT NULL DEFAULT "classic"')
            cols.add('mode')
        if 'player_id' not in cols:
            db.execute('ALTER TABLE leaderboard ADD COLUMN player_id TEXT NOT NULL DEFAULT ""')
            cols.add('player_id')
        # Migrate old keys to include mode prefix.
        for name_key_old, name, country, mode in db.execute('SELECT name_key,name,country,mode FROM leaderboard').fetchall():
            if ':id:' in name_key_old:
                continue
            m = mode or 'classic'
            new_key = m + ':' + (country or '') + ':' + name_key(name)
            if name_key_old == new_key:
                continue
            try:
                db.execute('UPDATE leaderboard SET name_key=?, mode=? WHERE name_key=?', (new_key, m, name_key_old))
            except Exception:
                db.execute('DELETE FROM leaderboard WHERE name_key=?', (name_key_old,))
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

    def room_load(self, code):
        with connect() as db:
            row = db.execute('SELECT state FROM rooms WHERE code=?', (code,)).fetchone()
        return json.loads(row[0]) if row else None

    def room_save(self, code, state):
        with connect() as db:
            db.execute('INSERT INTO rooms(code,state,updated) VALUES(?,?,?) ON CONFLICT(code) DO UPDATE SET state=excluded.state,updated=excluded.updated',
                       (code, json.dumps(state, ensure_ascii=False, separators=(',', ':')), time.time()))

    def room_delete(self, code):
        with connect() as db:
            db.execute('DELETE FROM rooms WHERE code=?', (code,))

    def room_purge(self):
        with connect() as db:
            db.execute('DELETE FROM rooms WHERE updated < ?', (time.time() - 43200,))

    def room_reply(self, action, data):
        try:
            self.send_json(200, room_handle(self, action, data))
        except RoomError as error:
            self.send_json(error.status, {'error': error.message})
        except Exception:
            self.send_json(503, {'error': 'Sunucu hatası'})

    def room_post(self, action):
        if action not in ('create', 'join', 'start', 'score', 'duration', 'mode', 'leave'):
            self.send_json(404, {'error': 'Not found'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 8192:
                raise ValueError()
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError()
        except (ValueError, TypeError):
            self.send_json(400, {'error': 'Invalid request'})
            return
        self.room_reply(action, data)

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
            query_args = parse_qs(request.query)
            country = query_args.get('country', [None])[0]
            if country is not None and country not in COUNTRIES:
                self.send_json(400, {'error': 'Invalid country'})
                return
            mode = query_args.get('mode', ['classic'])[0]
            if mode not in ALLOWED_MODES:
                mode = 'classic'
            try:
                offset = int(query_args.get('offset', ['0'])[0])
                limit = int(query_args.get('limit', ['50'])[0])
                if not 0 <= offset <= 1000000000 or not 1 <= limit <= 100:
                    raise ValueError()
            except ValueError:
                self.send_json(400, {'error': 'Invalid offset'})
                return
            pid = clean_player_id(query_args.get('id', [''])[0])
            with connect() as db:
                query = "SELECT name,score,max_combo,country,CASE WHEN player_id<>'' AND player_id=? THEN 1 ELSE 0 END FROM leaderboard WHERE mode=?"
                args = (pid, mode)
                if country:
                    query += ' AND country=?'
                    args = args + (country,)
                rows = db.execute(query + ' ORDER BY score DESC,max_combo DESC,name ASC,name_key ASC LIMIT ? OFFSET ?', args + (limit, offset)).fetchall()
            self.send_json(200, [{'name': n, 'score': s, 'maxCombo': c, 'country': k, 'me': bool(m)} for n, s, c, k, m in rows])
        elif path == '/api/rank':
            query_args = parse_qs(request.query)
            mode = query_args.get('mode', ['classic'])[0]
            if mode not in ALLOWED_MODES:
                mode = 'classic'
            pid = clean_player_id(query_args.get('id', [''])[0])
            if not pid:
                self.send_json(200, {'rank': None, 'self': None})
                return
            with connect() as db:
                row = db.execute('SELECT name,score,max_combo,country,name_key FROM leaderboard WHERE mode=? AND player_id=?', (mode, pid)).fetchone()
                if not row:
                    self.send_json(200, {'rank': None, 'self': None})
                    return
                name, value, combo, country, key = row
                better = rank_better_count(db, mode, value, combo, name, key)
            self.send_json(200, {'rank': better + 1, 'self': {'name': name, 'score': value, 'maxCombo': combo, 'country': country}})
        elif path == '/api/room/state':
            query = parse_qs(request.query)
            self.room_reply('state', {'code': query.get('code', [''])[0], 'token': query.get('token', [''])[0]})
        elif path in STATIC:
            filename, content_type = STATIC[path]
            self.send_body(200, content_type, (ROOT / filename).read_bytes())
        else:
            self.send_json(404, {'error': 'Not found'})

    def do_POST(self):
        path = urlsplit(self.path).path
        if path.startswith('/api/room/'):
            self.room_post(path.rsplit('/', 1)[-1])
            return
        if path != '/api/score':
            self.send_json(404, {'error': 'Not found'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 2048:
                raise ValueError()
            data = json.loads(self.rfile.read(length))
            name = str(data['name']).strip()[:16]
            country = data.get('country', '')
            mode = data.get('mode', 'classic')
            score, combo = data['score'], data.get('maxCombo', 0)
            player_id = clean_player_id(data.get('id'))
            if not name or any(ord(ch) < 32 for ch in name) or (country != '' and country not in COUNTRIES) or mode not in ALLOWED_MODES or type(score) is not int or not 0 < score <= 1000000000 or type(combo) is not int or not 0 <= combo <= min(score, 1000000):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            self.send_json(400, {'error': 'Invalid score'})
            return
        with connect() as db:
            save_score(db, name, score, combo, country, mode, player_id)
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
