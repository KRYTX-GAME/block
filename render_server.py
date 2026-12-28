import json
import os
import time
from functools import lru_cache
from threading import Lock
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import psycopg
from server import Handler, COUNTRIES, name_key, clean_player_id

DATABASE_URL = os.environ['DATABASE_URL']


def initialize():
    with psycopg.connect(DATABASE_URL, connect_timeout=15) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS leaderboard (
            name_key TEXT PRIMARY KEY, name TEXT NOT NULL, score BIGINT NOT NULL,
            max_combo INTEGER NOT NULL, country TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'classic')''')
        db.execute("ALTER TABLE leaderboard ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'classic'")
        # Migrate old keys to include mode prefix.
        db.execute("UPDATE leaderboard SET mode='classic' WHERE mode IS NULL")
        db.execute("UPDATE leaderboard SET name_key='classic:'||name_key WHERE name_key NOT LIKE 'classic:%' AND name_key NOT LIKE 'fall:%' AND name_key NOT LIKE 'timed%'")
        db.execute('CREATE INDEX IF NOT EXISTS leaderboard_rank_idx ON leaderboard (mode, score DESC, max_combo DESC, name, name_key)')
        db.execute('CREATE INDEX IF NOT EXISTS leaderboard_country_rank_idx ON leaderboard (mode, country, score DESC, max_combo DESC, name, name_key)')
        db.execute("ALTER TABLE leaderboard ADD COLUMN IF NOT EXISTS player_id TEXT NOT NULL DEFAULT ''")
        db.execute('CREATE INDEX IF NOT EXISTS leaderboard_player_idx ON leaderboard (mode, player_id)')
        db.execute('CREATE TABLE IF NOT EXISTS rooms (code TEXT PRIMARY KEY, state TEXT NOT NULL, updated DOUBLE PRECISION NOT NULL)')


rank_lock = Lock()


@lru_cache(maxsize=1024)
def cached_ranking(mode, country, offset, time_bucket, limit=50, pid=''):
    if mode not in ('classic', 'fall', 'timedClassic', 'timedFall'):
        mode = 'classic'
    # Short-lived snapshots avoid opening a database connection on every tap.
    with psycopg.connect(DATABASE_URL, connect_timeout=15) as db:
        sql = "SELECT name,score,max_combo,country,(player_id<>'' AND player_id=%s) FROM leaderboard WHERE mode=%s"
        args = [pid, mode]
        if country:
            sql += ' AND country=%s'
            args.append(country)
        rows = db.execute(sql + ' ORDER BY score DESC,max_combo DESC,name ASC,name_key ASC LIMIT %s OFFSET %s', args + [limit, offset]).fetchall()
    return [{'name': n, 'score': s, 'maxCombo': c, 'country': k, 'me': bool(m)} for n, s, c, k, m in rows]


class RenderHandler(Handler):
    # Online rooms live in Postgres on Render; the base Handler handles sqlite locally.
    def room_load(self, code):
        with psycopg.connect(DATABASE_URL, connect_timeout=15) as db:
            row = db.execute('SELECT state FROM rooms WHERE code=%s', (code,)).fetchone()
        return json.loads(row[0]) if row else None

    def room_save(self, code, state):
        with psycopg.connect(DATABASE_URL, connect_timeout=15) as db:
            db.execute('INSERT INTO rooms(code,state,updated) VALUES(%s,%s,%s) ON CONFLICT(code) DO UPDATE SET state=EXCLUDED.state,updated=EXCLUDED.updated',
                       (code, json.dumps(state, ensure_ascii=False, separators=(',', ':')), time.time()))

    def room_delete(self, code):
        with psycopg.connect(DATABASE_URL, connect_timeout=15) as db:
            db.execute('DELETE FROM rooms WHERE code=%s', (code,))

    def room_purge(self):
        with psycopg.connect(DATABASE_URL, connect_timeout=15) as db:
            db.execute('DELETE FROM rooms WHERE updated < %s', (time.time() - 43200,))

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path.startswith('/api/room/'):
            return Handler.do_GET(self)
        if url.path == '/api/rank':
            return self.rank_reply(url)
        if url.path != '/api/leaderboard':
            return super().do_GET()
        query = parse_qs(url.query)
        country = query.get('country', [None])[0]
        try:
            offset = int(query.get('offset', ['0'])[0])
            limit = int(query.get('limit', ['50'])[0])
            if not 0 <= offset <= 1000000000 or not 1 <= limit <= 100 or (country is not None and country not in COUNTRIES):
                raise ValueError()
        except ValueError:
            return self.send_json(400, {'error': 'Invalid query'})
        mode = query.get('mode', ['classic'])[0]
        if mode not in ('classic', 'fall', 'timedClassic', 'timedFall'):
            mode = 'classic'
        pid = clean_player_id(query.get('id', [''])[0])
        try:
            with rank_lock:
                rows = cached_ranking(mode, country, offset, int(time.monotonic() // 10), limit, pid)
            self.send_json(200, rows)
        except psycopg.Error:
            self.send_json(503, {'error': 'Database unavailable'})

    def rank_reply(self, url):
        query = parse_qs(url.query)
        mode = query.get('mode', ['classic'])[0]
        if mode not in ('classic', 'fall', 'timedClassic', 'timedFall'):
            mode = 'classic'
        pid = clean_player_id(query.get('id', [''])[0])
        if not pid:
            return self.send_json(200, {'rank': None, 'self': None})
        try:
            with rank_lock, psycopg.connect(DATABASE_URL, connect_timeout=15) as db:
                row = db.execute('SELECT name,score,max_combo,country,name_key FROM leaderboard WHERE mode=%s AND player_id=%s', (mode, pid)).fetchone()
                if not row:
                    return self.send_json(200, {'rank': None, 'self': None})
                name, value, combo, country, key = row
                better = db.execute('''SELECT COUNT(*) FROM leaderboard WHERE mode=%s AND
                    (score>%s OR (score=%s AND max_combo>%s) OR (score=%s AND max_combo=%s AND (name<%s OR (name=%s AND name_key<%s))))''',
                    (mode, value, value, combo, value, combo, name, name, key)).fetchone()[0]
            self.send_json(200, {'rank': better + 1, 'self': {'name': name, 'score': value, 'maxCombo': combo, 'country': country}})
        except psycopg.Error:
            self.send_json(503, {'error': 'Database unavailable'})

    def do_POST(self):
        path = urlsplit(self.path).path
        if path.startswith('/api/room/'):
            return Handler.do_POST(self)
        if path != '/api/score':
            return self.send_json(404, {'error': 'Not found'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 2048:
                raise ValueError()
            data = json.loads(self.rfile.read(length))
            name = str(data['name']).strip()[:16]
            country = data.get('country', '')
            mode = data.get('mode', 'classic')
            score, combo = data['score'], data.get('maxCombo', 0)
            pid = clean_player_id(data.get('id'))
            if not name or any(ord(ch) < 32 for ch in name) or (country != '' and country not in COUNTRIES) or mode not in ('classic', 'fall', 'timedClassic', 'timedFall') or type(score) is not int or not 0 < score <= 1000000000 or type(combo) is not int or not 0 <= combo <= min(score, 1000000):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            return self.send_json(400, {'error': 'Invalid score'})
        try:
            with psycopg.connect(DATABASE_URL, connect_timeout=15) as db:
                if pid:
                    key = mode + ':id:' + pid
                    # First score with a device id: claim the old name-based record once.
                    if not db.execute('SELECT 1 FROM leaderboard WHERE name_key=%s', (key,)).fetchone():
                        for old in (mode + ':' + country + ':' + name_key(name), country + ':' + name_key(name), name_key(name)):
                            legacy = db.execute('SELECT score,max_combo FROM leaderboard WHERE name_key=%s', (old,)).fetchone()
                            if legacy:
                                score, combo = max(score, legacy[0]), max(combo, legacy[1])
                                db.execute('DELETE FROM leaderboard WHERE name_key=%s', (old,))
                                break
                    db.execute('''INSERT INTO leaderboard(name_key,name,score,max_combo,country,mode,player_id)
                        VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(name_key) DO UPDATE SET
                        name=EXCLUDED.name, score=GREATEST(leaderboard.score,EXCLUDED.score),
                        max_combo=GREATEST(leaderboard.max_combo,EXCLUDED.max_combo),
                        country=EXCLUDED.country, mode=EXCLUDED.mode, player_id=EXCLUDED.player_id''',
                        (key, name, score, combo, country, mode, pid))
                else:
                    key = mode + ':' + country + ':' + name_key(name)
                    db.execute('''INSERT INTO leaderboard(name_key,name,score,max_combo,country,mode)
                        VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(name_key) DO UPDATE SET
                        name=EXCLUDED.name, score=GREATEST(leaderboard.score,EXCLUDED.score),
                        max_combo=GREATEST(leaderboard.max_combo,EXCLUDED.max_combo),
                        country=EXCLUDED.country, mode=EXCLUDED.mode''',
                        (key, name, score, combo, country, mode))
            self.send_json(200, {'ok': True})
        except psycopg.Error:
            self.send_json(503, {'error': 'Database unavailable'})


if __name__ == '__main__':
    initialize()
    ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '10000'))), RenderHandler).serve_forever()
