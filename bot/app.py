import asyncio, os, time, json, secrets, traceback
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from . import db, market, brain, signals
from . import engine as paper

ROOT = brain.ROOT
db.init()
if db.get('start_balance') is None:
    if paper.MODE == 'live':
        db.put('start_balance', paper.equity()); db.put('paused', False); db.put('next_check', 0)
    else:
        db.put('start_balance', 1000.0); db.put('balance', 1000.0); db.put('paused', False); db.put('next_check', 0)
PWD_FILE = os.path.join(ROOT, 'data', 'panel_password.txt')
if not os.path.exists(PWD_FILE):
    open(PWD_FILE, 'w').write(secrets.token_urlsafe(9))
PASSWORD = open(PWD_FILE).read().strip()

app = FastAPI()
state = {'running': False, 'started': None, 'last_error': None, 'events': [], 'prices': {}, 'step': None}


async def monitor():
    last_oi = 0
    while True:
        try:
            tk = await asyncio.to_thread(market.tickers)
            prices = {s: float(t['lastPrice']) for s, t in tk.items()}
            state['prices'] = prices
            ev = await asyncio.to_thread(paper.tick, prices)
            paper.apply_funding(tk)
            for e in ev:
                db.log('trade', 'paper', e)
            if ev:
                state['events'] += [f"{brain.fmt_ts(time.time())} {e}" for e in ev]
                if any(e.startswith(('СТОП', 'ТЕЙК', 'ЛИМИТКА', 'ЗАКРЫТА', '⛔')) for e in ev):
                    db.put('next_check', min(db.get('next_check', 0), max(time.time() + 120, last_call() + MIN_GAP)))
            al = db.get('alerts') or []
            hit = [a for a in al if prices.get(a.get('symbol')) and (
                (a.get('above') and prices[a['symbol']] >= float(a['above'])) or (a.get('below') and prices[a['symbol']] <= float(a['below'])))]
            if hit:
                db.put('alerts', [a for a in al if a not in hit])
                for a in hit:
                    db.log('info', 'monitor', f"🔔 алерт {a['symbol']}: цена {prices[a['symbol']]} — {a.get('note','')}. Бужу Opus")
                state['events'] += [f"{brain.fmt_ts(time.time())} АЛЕРТ {a['symbol']} цена {prices[a['symbol']]} ({a.get('note','')})" for a in hit]
                db.put('next_check', min(db.get('next_check', 0), max(time.time(), last_call() + MIN_GAP)))
            bar_close = int(time.time() // 14400) * 14400
            if time.time() - bar_close >= 60 and db.get('last_scan_bar') != bar_close:
                db.put('last_scan_bar', bar_close)
                sigs, _ = await asyncio.to_thread(signals.scan)
                held = {p['symbol'] for p in db.rows('SELECT symbol FROM positions UNION SELECT symbol FROM orders')}
                fresh = [x for x in sigs if x['symbol'] not in held or x['rule'] == 'T']
                if fresh:
                    for x in fresh:
                        db.log('trade', 'signals', '📡 ' + signals.fmt(x))
                    state['events'] += [f"{brain.fmt_ts(time.time())} " + signals.fmt(x) for x in fresh]
                    db.put('next_check', 0)      # сигнал по стратегии — будим Opus сразу
                else:
                    db.log('info', 'signals', 'закрылась 4h-свеча: сигналов T/B нет')
            if time.time() - last_oi >= 300:
                last_oi = time.time()
                with db.conn() as c:
                    c.executemany('INSERT INTO oi VALUES(?,?,?,?)', [(last_oi, s, float(t['holdVol']), float(t['lastPrice'])) for s, t in tk.items()])
                    c.execute('DELETE FROM oi WHERE ts<?', (last_oi - 3 * 86400,))
                db.exe('INSERT INTO equity VALUES(?,?)', (last_oi, await asyncio.to_thread(paper.equity, prices)))
            state['last_error'] = None if (state['last_error'] or '').startswith('monitor') else state['last_error']
        except Exception as e:
            if state['last_error'] != f'monitor: {e}':
                db.log('error', 'monitor', f'ошибка мониторинга: {e}')
            state['last_error'] = f'monitor: {e}'
        await asyncio.sleep(20)


MIN_GAP = 10 * 60   # пробуждения по событиям не чаще, чем раз в 10 минут


def last_call():
    r = db.rows('SELECT MAX(ts) t FROM decisions')
    return r[0]['t'] or 0


async def scheduler():
    await asyncio.sleep(10)
    while True:
        try:
            if not db.get('paused') and not state['running'] and time.time() >= db.get('next_check', 0):
                ct = brain.calls_today()
                if ct['n'] >= brain.max_calls_day():
                    if state.get('budget_note') != time.strftime('%Y-%m-%d'):
                        state['budget_note'] = time.strftime('%Y-%m-%d')
                        db.log('warn', 'scheduler', f"дневной лимит вызовов Opus ({brain.max_calls_day()}) исчерпан — до 00:00 UTC только стопы/тейки на бирже")
                    t = time.gmtime(); db.put('next_check', time.mktime((t.tm_year, t.tm_mon, t.tm_mday + 1, 0, 1, 0, 0, 0, 0)) - time.timezone)
                else:
                    if paper.MODE == 'live':
                        h = await asyncio.to_thread(paper.halted)
                        if h and 'просадка' in h:
                            db.put('paused', True); db.log('error', 'risk', '⛔ ' + h); continue
                    await run_cycle()
        except Exception:
            state['last_error'] = traceback.format_exc()[-1500:]
            db.log('error', 'scheduler', 'сбой планировщика', state['last_error'])
        await asyncio.sleep(15)


async def run_cycle(kind=None):
    if state['running']:
        return
    if kind is None and db.get('force_kind'):
        kind = db.get('force_kind'); db.put('force_kind', None)
        db.put('last_review', time.strftime('%Y-%m-%d', time.gmtime()))
    if kind is None:
        today = time.strftime('%Y-%m-%d', time.gmtime())
        if not os.path.exists(brain.STRATEGY):
            kind = 'genesis'
        elif db.get('last_review') != today and db.rows('SELECT id FROM trades LIMIT 1'):
            kind = 'review'
        else:
            kind = 'check'
        if kind == 'review':
            db.put('last_review', today)
    state['running'], state['started'], state['step'] = kind, time.time(), None
    ev, state['events'] = state['events'], []
    try:
        await brain.cycle(kind, ev, state)
    finally:
        state['running'] = False


@app.on_event('startup')
async def start():
    db.log('info', 'system', f'сервис запущен ({paper.MODE.upper()})')
    asyncio.create_task(monitor())
    asyncio.create_task(scheduler())


@app.get('/')
def index():
    return FileResponse(os.path.join(ROOT, 'web', 'index.html'))


@app.get('/api/state')
def api_state():
    prices = state['prices']
    pos = db.rows('SELECT * FROM positions')
    for p in pos:
        p['price'] = prices.get(p['symbol']); p['upnl'] = paper.upnl(p, p['price']) if p['price'] else 0
    ct = brain.calls_today()
    st = db.rows('SELECT COUNT(*) n, COALESCE(SUM(pnl>0),0) w, COALESCE(SUM(pnl),0) s, AVG(r) r FROM trades')[0]
    strat = open(brain.STRATEGY).read() if os.path.exists(brain.STRATEGY) else ''
    return {'equity': paper.equity(prices) if prices or paper.MODE == 'live' else paper.balance(), 'start': db.get('start_balance'),
            'calls_today': ct['n'], 'max_calls_day': brain.max_calls_day(), 'peak': db.get('peak_equity'), 'notes': (db.get('owner_notes') or [])[-5:],
            'balance': paper.balance(), 'day_pnl': paper.day_pnl(), 'paused': db.get('paused'), 'running': state['running'],
            'started': state['started'], 'step': state['step'], 'next_check': db.get('next_check'), 'last_error': state['last_error'],
            'positions': pos, 'orders': db.rows('SELECT * FROM orders'), 'alerts': db.get('alerts') or [],
            'trades': db.rows('SELECT * FROM trades ORDER BY closed DESC LIMIT 100'), 'stats': st, 'limits': paper.limits(),
            'strategy': strat, 'model': brain.MODEL, 'prices': {o['symbol']: prices.get(o['symbol']) for o in db.rows('SELECT symbol FROM orders')}, 'mode': paper.MODE.upper(),
            'equity_curve': db.rows('SELECT ts, equity FROM equity WHERE ts>? ORDER BY ts', (time.time() - 30 * 86400,))[::3]}


@app.get('/api/decisions')
def api_decisions(n: int = 30):
    rs = db.rows('SELECT * FROM decisions ORDER BY ts DESC LIMIT ?', (n,))
    for r in rs:
        r['actions'] = json.loads(r['actions']); r['results'] = json.loads(r['results'])
    return rs


@app.get('/api/logs')
def api_logs(after: int = 0, limit: int = 300):
    if after:
        return db.rows('SELECT * FROM logs WHERE id>? ORDER BY id LIMIT ?', (after, limit))
    return db.rows('SELECT * FROM logs ORDER BY id DESC LIMIT ?', (limit,))[::-1]


@app.get('/api/strategy')
def api_strategy():
    return {'versions': db.rows('SELECT * FROM strategy_versions ORDER BY id DESC'),
            'lessons': db.rows('SELECT * FROM lessons ORDER BY id DESC')}


@app.post('/api/control')
async def control(req: Request):
    d = await req.json()
    if d.get('password') != PASSWORD:
        raise HTTPException(403, 'неверный пароль')
    a = d.get('action')
    a != 'note' and db.log('info', 'panel', {'pause': 'пауза из панели', 'resume': 'запуск из панели', 'run_now': 'внеплановая проверка из панели', 'research': 'исследование в лаборатории из панели',
                             'close_all': 'закрыть всё из панели'}.get(a, a))
    if a == 'pause':
        db.put('paused', True)
    elif a == 'resume':
        db.put('paused', False)
    elif a == 'research':
        db.put('force_kind', 'research'); db.put('next_check', 0); db.put('paused', False)
    elif a == 'run_now':
        db.put('next_check', 0); db.put('paused', False)
    elif a == 'note':
        text = (d.get('text') or '').strip()[:1000]
        if text:
            db.put('owner_notes', ((db.get('owner_notes') or []) + [{'ts': time.time(), 'text': text}])[-10:])
            db.log('info', 'panel', f'✉ сообщение для Opus: {text}')
            if d.get('wake'):
                db.put('next_check', 0)
    elif a == 'close_all':
        for o in db.rows('SELECT * FROM orders'):
            await asyncio.to_thread(paper.act, {'type': 'cancel', 'order_id': o['id']}, state['prices'], {})
        for p in db.rows('SELECT * FROM positions'):
            await asyncio.to_thread(paper.act, {'type': 'close', 'position_id': p['id']}, state['prices'], {})
        db.exe('DELETE FROM orders')
        db.put('paused', True)
    else:
        raise HTTPException(400, 'неизвестное действие')
    return {'ok': True}
