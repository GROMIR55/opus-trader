import sqlite3, json, time, os
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data')
os.makedirs(DATA, exist_ok=True)
MODE_FILE = os.path.join(DATA, 'mode.txt')
MODE = open(MODE_FILE).read().strip() if os.path.exists(MODE_FILE) else 'paper'
PATH = os.path.join(DATA, 'live.db' if MODE == 'live' else 'trader.db')


def conn():
    c = sqlite3.connect(PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init():
    with conn() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS positions(id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, qty REAL, entry REAL,
            stop REAL, take REAL, leverage REAL, opened REAL, expires REAL, reason TEXT, fees REAL DEFAULT 0, stop0 REAL);
        CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, qty REAL, price REAL,
            stop REAL, take REAL, leverage REAL, created REAL, expires REAL, hold_hours REAL, reason TEXT);
        CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, qty REAL, entry REAL, exit REAL,
            pnl REAL, fees REAL, opened REAL, closed REAL, exit_reason TEXT, reason TEXT, r REAL);
        CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, summary TEXT, actions TEXT,
            results TEXT, raw TEXT, secs REAL);
        CREATE TABLE IF NOT EXISTS oi(ts REAL, symbol TEXT, hold REAL, price REAL);
        CREATE INDEX IF NOT EXISTS oi_sym ON oi(symbol, ts);
        CREATE TABLE IF NOT EXISTS equity(ts REAL, equity REAL);
        CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY, ts REAL, level TEXT, src TEXT, msg TEXT, detail TEXT);
        CREATE TABLE IF NOT EXISTS strategy_versions(id INTEGER PRIMARY KEY, ts REAL, text TEXT, reason TEXT);
        CREATE TABLE IF NOT EXISTS lessons(id INTEGER PRIMARY KEY, ts REAL, text TEXT);
        ''')
        for t in ('positions', 'orders'):
            cols = [r[1] for r in c.execute(f'PRAGMA table_info({t})')]
            if 'ex_id' not in cols:
                c.execute(f'ALTER TABLE {t} ADD COLUMN ex_id TEXT')
        for t, col in (('positions', 'take0'), ('trades', 'stop0'), ('trades', 'take0'), ('trades', 'whatif_r'), ('trades', 'whatif_note')):
            if col not in [r[1] for r in c.execute(f'PRAGMA table_info({t})')]:
                c.execute(f"ALTER TABLE {t} ADD COLUMN {col} {'TEXT' if col == 'whatif_note' else 'REAL'}")
        cols = [r[1] for r in c.execute('PRAGMA table_info(decisions)')]
        for col in ('cost', 'tokens'):
            if col not in cols:
                c.execute(f'ALTER TABLE decisions ADD COLUMN {col} REAL')


def get(k, default=None):
    with conn() as c:
        r = c.execute('SELECT v FROM kv WHERE k=?', (k,)).fetchone()
    return json.loads(r['v']) if r else default


def put(k, v):
    with conn() as c:
        c.execute('INSERT OR REPLACE INTO kv VALUES(?,?)', (k, json.dumps(v)))


def rows(sql, args=()):
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def exe(sql, args=()):
    with conn() as c:
        return c.execute(sql, args).lastrowid


def log(level, src, msg, detail=None):
    """level: info | trade | opus | tool | warn | error"""
    exe('INSERT INTO logs(ts,level,src,msg,detail) VALUES(?,?,?,?,?)', (time.time(), level, src, msg[:2000], (detail or '')[:6000] or None))
    exe('DELETE FROM logs WHERE id < (SELECT MAX(id) - 20000 FROM logs)')
