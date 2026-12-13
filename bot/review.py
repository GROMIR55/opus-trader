"""«А что если»: для сделок, закрытых вручную или по подтянутому стопу, считает, чем бы кончилась сделка по исходному плану
(исходный стоп stop0 / тейк take0). Это обратная связь Opus о цене его вмешательств."""
import time
from . import db, market

HORIZON = 48 * 3600


def interfered(t):
    if not t.get('stop0'):
        return False
    if t['exit_reason'] in ('manual', 'time', 'nostop'):
        return True
    return t['exit_reason'] == 'stop' and abs(t['exit'] - t['stop0']) / t['stop0'] > 0.003


def evaluate(t, kl):
    s = 1 if t['side'] == 'long' else -1
    risk = abs(t['entry'] - t['stop0'])
    end = t['opened'] + HORIZON
    last = None
    for k in kl:
        if k['t'] + 300 <= t['closed'] or k['t'] > end:
            continue
        last = k
        hi, lo = float(k['h']), float(k['l'])
        hit_stop = hi >= t['stop0'] if s < 0 else lo <= t['stop0']
        hit_take = t['take0'] and (lo <= t['take0'] if s < 0 else hi >= t['take0'])
        if hit_stop:
            return -1.0, 'по плану выбило бы исходный стоп', True
        if hit_take:
            return abs(t['take0'] - t['entry']) / risk, 'по плану взял бы тейк', True
    if not last:
        return None, '', False
    r = s * (float(last['c']) - t['entry']) / risk
    done = time.time() > end
    return r, ('по плану закрылась бы по времени' if done else 'исход по плану ещё не ясен, сейчас'), done


def update():
    rows = [t for t in db.rows('SELECT * FROM trades WHERE whatif_note IS NULL OR whatif_note LIKE "исход%" ORDER BY closed DESC LIMIT 30')
            if interfered(t)]
    cache = {}
    for t in rows:
        if t['symbol'] not in cache:
            try:
                cache[t['symbol']] = market.klines(t['symbol'], '5m', 2000)
            except Exception:
                cache[t['symbol']] = []
        r, note, done = evaluate(t, cache[t['symbol']])
        if r is None:
            continue
        db.exe('UPDATE trades SET whatif_r=?, whatif_note=? WHERE id=?', (r, note if done else f'исход по плану ещё не ясен, сейчас {r:+.2f}R', t['id']))


def summary():
    ts = [t for t in db.rows('SELECT * FROM trades WHERE whatif_r IS NOT NULL ORDER BY closed DESC LIMIT 50')]
    if not ts:
        return ''
    act = sum(t['r'] or 0 for t in ts)
    plan = sum(t['whatif_r'] for t in ts)
    lines = [f"ЦЕНА ТВОИХ ВМЕШАТЕЛЬСТВ (ручные закрытия и подтянутые стопы, {len(ts)} сделок): фактически {act:+.2f}R, "
             f"если бы держал исходный план — {plan:+.2f}R (разница {act-plan:+.2f}R)."]
    for t in ts[:8]:
        lines.append(f"- {time.strftime('%m-%d %H:%M', time.gmtime(t['opened']))} {t['symbol']} {t['side']} вход {t['entry']:.6g}: "
                     f"закрыл {t['exit_reason']} {t['r']:+.2f}R; {t['whatif_note']} {t['whatif_r']:+.2f}R")
    return '\n'.join(lines)
